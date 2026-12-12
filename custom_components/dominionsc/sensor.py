"""
Sensor platform for the dominionsc integration.

This module defines the HA sensor entities that appear in the UI. Sensors
expose billing and account metadata fetched by the coordinator.

Important: the primary data delivered by this integration is **not** through
sensors. Hourly energy consumption and cost data goes directly into the HA
recorder as long-term statistics (see the coordinator) and surfaces in the
Energy Dashboard. Sensors are supplementary, diagnostic entities that show
things like billing cycle cost-to-date and the timestamp of the most recent
data interval.

Sensor types
------------
**Account sensors** (one set per account — ELECTRIC, GAS)
    - ``last_changed``: timestamp of the most recent interval inserted into
      statistics. Useful for checking data freshness.

**Billing sensors** (one set per service address, only when forecast is available)
    - ``cost_to_date``:    Dominion's reported current-cycle spend so far.
    - ``forecasted_cost``: Projected end-of-cycle spend.
    - ``typical_cost``:    Historical average for comparison.
    - ``start_date``:      Billing cycle start (disabled by default in UI).
    - ``end_date``:        Billing cycle end (disabled by default in UI).
    - ``last_updated``:    Timestamp of the coordinator's most recent poll.
    - ``days_remaining``:  Whole days until the billing cycle ends.
    - ``forecast_vs_typical``: Forecast minus last year's cost for the same period.

**Usage sensor** (one per service address with an ELECTRIC account)
    - ``electric_cycle_usage``: kWh recorded in statistics this billing cycle.

**Time-of-use period sensor** (Rates 5 and 7 only)
    - ``current_electric_period``: on_peak / off_peak / super_off_peak right now.

All sensors are ``EntityCategory.DIAGNOSTIC`` so they appear in the
Diagnostics section rather than cluttering the main device page.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfTime, UnitOfVolume
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    CONF_GAS_COST_MODE,
    COST_MODE_NONE,
    COST_MODE_RATE_1,
    COST_MODE_RATE_5,
    COST_MODE_RATE_6,
    COST_MODE_RATE_7,
    COST_MODE_RATE_8,
    DOMAIN,
    clean_service_addr,
)
from .coordinator import (
    DominionSCAccountData,
    DominionSCConfigEntry,
    DominionSCCoordinator,
    DominionSCData,
)
from .cost import _resolve_cost_config, _resolve_gas_cost_config
from .current_rate import CurrentRate, resolve_current_rate

# All data updates go through the shared coordinator; sensors do not need to
# make independent API calls, so parallel updates provide no benefit.
PARALLEL_UPDATES = 0

# Rate plans that price by time-of-use period.
TOU_COST_MODES = frozenset({COST_MODE_RATE_5, COST_MODE_RATE_7})
# Rate plans that price by cumulative usage tier.
TIERED_COST_MODES = frozenset({COST_MODE_RATE_1, COST_MODE_RATE_6, COST_MODE_RATE_8})


@dataclass(frozen=True, kw_only=True)
class DominionSCAccountSensorDescription(SensorEntityDescription):
    """
    Sensor description for per-account sensors (ELECTRIC, GAS).

    Inherits all standard HA ``SensorEntityDescription`` fields (key,
    translation_key, device_class, unit, etc.) and adds ``value_fn`` so each
    sensor can declare inline how to extract its value from the account's
    data slice.

    Attributes:
        value_fn: A callable that accepts a
                  :class:`~.models.DominionSCAccountData` and returns the
                  sensor's current state value. Returning ``None`` marks the
                  sensor as unavailable.

    """

    value_fn: Callable[[DominionSCAccountData], str | float | date | datetime | None]


@dataclass(frozen=True, kw_only=True)
class DominionSCBillingSensorDescription(SensorEntityDescription):
    """
    Sensor description for billing sensors shared across a service address.

    Attributes:
        value_fn:      A callable that accepts the full
                       :class:`~.models.DominionSCData` snapshot and returns the
                       sensor's current state value. Returning ``None`` marks the
                       sensor as unavailable.
        last_reset_fn: Optional: return the UTC datetime at which a TOTAL sensor
                       last reset. Only needed for sensors whose value resets
                       mid-stream (e.g. cost_to_date resets at the start of each
                       billing cycle).

    """

    value_fn: Callable[[DominionSCData], str | float | date | datetime | None]
    last_reset_fn: Callable[[DominionSCData], datetime | None] | None = None
    # Optional: extra state attributes (shown in the entity's more-info dialog).
    attrs_fn: Callable[[DominionSCData], dict[str, Any] | None] | None = None
    # True for values that depend on the calendar date (e.g. days remaining), so
    # the entity re-evaluates just after local midnight instead of waiting for
    # the next 6-hour poll.
    refresh_daily: bool = False


def _days_remaining(data: DominionSCData) -> int | None:
    """
    Whole days from today (local) until the billing cycle's last day.

    Zero on the last day, and never negative: ``end_date`` is Dominion's
    projected end, so the cycle can briefly outlive it before the next poll
    brings the new cycle.
    """
    if data.forecast is None:
        return None
    return max((data.forecast.end_date - dt_util.now().date()).days, 0)


def _forecast_vs_typical(data: DominionSCData) -> float | None:
    """
    Projected cycle cost minus last year's cost for the same period.

    ``None`` when Dominion has no prior-year figure (``typical_cost`` is
    ``None``), so the sensor is unavailable rather than misleadingly zero.
    """
    forecast = data.forecast
    if forecast is None or forecast.typical_cost is None:
        return None
    return round(forecast.forecasted_cost - forecast.typical_cost, 2)


def _forecast_attributes(data: DominionSCData) -> dict[str, Any] | None:
    """Explain how the forecast is derived, with the inputs for checking it."""
    forecast = data.forecast
    if forecast is None:
        return None
    return {
        "note": (
            "Dominion projects this as cost per day x days in bill. It is calculated "
            "separately from the accrued cost to date, so near the end of the cycle it "
            "can come out slightly below what has already been spent; in that case it "
            "is raised to the accrued cost."
        ),
        "cost_per_day": forecast.cost_per_day,
        "days_in_bill": forecast.days_in_bill,
    }


def _cycle_start(data: DominionSCData) -> datetime | None:
    """Return local midnight at the start of the billing cycle, or ``None``."""
    if data.forecast is None:
        return None
    return dt_util.start_of_local_day(data.forecast.start_date)


# ---------------------------------------------------------------------------
# Per-account sensor descriptors
# ---------------------------------------------------------------------------
# One set of these is registered for each account type (ELECTRIC, GAS) found
# on the service address. The ``value_fn`` receives the account's
# DominionSCAccountData instance.

ACCOUNT_SENSORS: tuple[DominionSCAccountSensorDescription, ...] = (
    DominionSCAccountSensorDescription(
        key="last_changed",
        translation_key="last_changed",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        # ``last_changed`` is the end_time of the most recent usage interval
        # that was successfully inserted into statistics. ``None`` means no
        # statistics have been inserted yet (waiting for API data).
        value_fn=lambda data: data.last_changed,
    ),
)

# ---------------------------------------------------------------------------
# Billing sensor descriptors (shared across all accounts for a service address)
# ---------------------------------------------------------------------------
# These are only registered when the coordinator's forecast is not None.
# The ``value_fn`` receives the full DominionSCData instance.

BILLING_SENSORS: tuple[DominionSCBillingSensorDescription, ...] = (
    DominionSCBillingSensorDescription(
        key="cost_to_date",
        translation_key="cost_to_date",
        device_class=SensorDeviceClass.MONETARY,
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="USD",
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        # Cost accumulated so far in the current billing cycle (from Dominion API).
        value_fn=lambda data: data.forecast.cost_to_date if data.forecast else None,
        # Signal the billing cycle start so HA correctly handles the monthly reset.
        last_reset_fn=lambda data: (
            datetime.combine(data.forecast.start_date, datetime.min.time(), tzinfo=UTC) if data.forecast else None
        ),
    ),
    DominionSCBillingSensorDescription(
        key="forecasted_cost",
        translation_key="forecasted_cost",
        device_class=SensorDeviceClass.MONETARY,
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="USD",
        # No state_class: HA only allows None or TOTAL for MONETARY sensors,
        # and this value isn't a running total -- it's Dominion's point-in-time
        # projection for the current billing cycle, which can rise or fall
        # between polls as usage patterns change.
        suggested_display_precision=2,
        # Dominion's projected end-of-cycle cost based on current usage trend.
        value_fn=lambda data: data.forecast.forecasted_cost if data.forecast else None,
        attrs_fn=_forecast_attributes,
    ),
    DominionSCBillingSensorDescription(
        key="typical_cost",
        translation_key="typical_cost",
        device_class=SensorDeviceClass.MONETARY,
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="USD",
        # No state_class: see forecasted_cost above -- MONETARY only allows
        # None or TOTAL, and this is a historical-average reference value.
        suggested_display_precision=2,
        # Historical average cost for this time of year (from Dominion API).
        value_fn=lambda data: data.forecast.typical_cost if data.forecast else None,
    ),
    DominionSCBillingSensorDescription(
        key="start_date",
        translation_key="start_date",
        device_class=SensorDeviceClass.DATE,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,  # Hidden by default; enable if needed
        value_fn=lambda data: data.forecast.start_date if data.forecast else None,
    ),
    DominionSCBillingSensorDescription(
        key="end_date",
        translation_key="end_date",
        device_class=SensorDeviceClass.DATE,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,  # Hidden by default; enable if needed
        value_fn=lambda data: data.forecast.end_date if data.forecast else None,
    ),
    DominionSCBillingSensorDescription(
        key="last_updated",
        translation_key="last_updated",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        # UTC timestamp set by the coordinator after each successful poll.
        value_fn=lambda data: data.last_updated,
    ),
    DominionSCBillingSensorDescription(
        key="data_through",
        translation_key="data_through",
        device_class=SensorDeviceClass.DATE,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,  # Hidden by default; enable if needed
        # The date Dominion's cost-to-date and usage run through. It trails today
        # by the API's data delay, which explains why cost to date lags reality.
        value_fn=lambda data: data.forecast.current_date if data.forecast else None,
    ),
    DominionSCBillingSensorDescription(
        key="days_remaining",
        translation_key="days_remaining",
        device_class=SensorDeviceClass.DURATION,
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=UnitOfTime.DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_days_remaining,
        refresh_daily=True,
    ),
    DominionSCBillingSensorDescription(
        key="forecast_vs_typical",
        translation_key="forecast_vs_typical",
        device_class=SensorDeviceClass.MONETARY,
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement="USD",
        # No state_class: MONETARY only allows None or TOTAL, and a signed
        # difference of two projections is neither a running total nor reset.
        suggested_display_precision=2,
        value_fn=_forecast_vs_typical,
    ),
)

# Electric usage so far this billing cycle -- registered when the service address
# has an ELECTRIC account. Read from the recorder statistics, so it lags the
# meter by Dominion's data delay. For multi-register (net-metered) accounts it
# is net usage (import minus export), which can be negative. It can trail by one
# more poll, because rows imported in the current poll may not be saved yet. Not
# meant for the Energy dashboard: the hourly consumption statistics already feed
# it, so adding this would count usage twice.
ELECTRIC_CYCLE_USAGE_SENSOR = DominionSCBillingSensorDescription(
    key="electric_cycle_usage",
    translation_key="electric_cycle_usage",
    device_class=SensorDeviceClass.ENERGY,
    entity_category=EntityCategory.DIAGNOSTIC,
    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    state_class=SensorStateClass.TOTAL,
    suggested_display_precision=1,
    value_fn=lambda data: data.electric_cycle_kwh,
    last_reset_fn=_cycle_start,
)

# Gas usage so far this billing cycle -- registered when the service address has a
# GAS account. Same source and caveats as the electric sensor above, and likewise
# not meant for the Energy dashboard.
GAS_CYCLE_USAGE_SENSOR = DominionSCBillingSensorDescription(
    key="gas_cycle_usage",
    translation_key="gas_cycle_usage",
    device_class=SensorDeviceClass.GAS,
    entity_category=EntityCategory.DIAGNOSTIC,
    entity_registry_enabled_default=False,  # Hidden by default; enable if needed
    native_unit_of_measurement=UnitOfVolume.CUBIC_FEET,
    state_class=SensorStateClass.TOTAL,
    suggested_display_precision=1,
    value_fn=lambda data: data.gas_cycle_usage,
    last_reset_fn=_cycle_start,
)


# Gas cost so far this billing cycle -- registered only when gas cost statistics
# are being written. The key predates the label and is kept so existing entities
# are not orphaned.
GAS_COST_SENSOR = DominionSCBillingSensorDescription(
    key="gas_cost_to_date",
    translation_key="gas_cost_to_date",
    device_class=SensorDeviceClass.MONETARY,
    entity_category=EntityCategory.DIAGNOSTIC,
    native_unit_of_measurement="USD",
    state_class=SensorStateClass.TOTAL,
    suggested_display_precision=2,
    value_fn=lambda data: data.gas_cost_to_date,
    last_reset_fn=_cycle_start,
)


# Current-rate sensors — registered when a rate plan is selected. The value is
# computed from the plan at read time (not stored), so the entity re-evaluates
# every minute to catch time-of-use and season changes between polls.
ELECTRIC_RATE_SENSOR = SensorEntityDescription(
    key="current_electric_rate",
    translation_key="current_electric_rate",
    state_class=SensorStateClass.MEASUREMENT,
    native_unit_of_measurement="USD/kWh",
    suggested_display_precision=5,
)
# Time-of-use period in effect -- Rates 5 and 7 only. The options mirror the
# ``TimeOfUsePeriod.name`` values in the library's Rate 5 / Rate 7 plans.
ELECTRIC_PERIOD_SENSOR = SensorEntityDescription(
    key="current_electric_period",
    translation_key="current_electric_period",
    device_class=SensorDeviceClass.ENUM,
    options=["on_peak", "off_peak", "super_off_peak"],
)
# Usage tier in force -- tiered plans (Rates 1, 6 and 8) only. The state is the
# library's tier name; the attributes carry the tier's ceiling and the kWh left.
ELECTRIC_TIER_SENSOR = SensorEntityDescription(
    key="current_electric_tier",
    translation_key="current_electric_tier",
    entity_registry_enabled_default=False,  # Hidden by default; enable if needed
)
GAS_RATE_SENSOR = SensorEntityDescription(
    key="current_gas_rate",
    translation_key="current_gas_rate",
    state_class=SensorStateClass.MEASUREMENT,
    native_unit_of_measurement="USD/therm",
    suggested_display_precision=5,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DominionSCConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """
    Set up sensor entities for a DominionSC config entry.

    Called by HA after ``__init__.async_setup_entry`` has Initialized the
    coordinator and forwarded platform setup. Creates one
    :class:`DominionSCSensor` per (account, sensor description) combination
    for account sensors, and one per billing sensor description if a forecast
    is available.

    All entities share a single HA device (keyed on the service address) so
    they appear grouped in the device registry.

    Args:
        hass:               The Home Assistant instance.
        entry:              The config entry being set up.
        async_add_entities: Callback to register the new sensor entities.

    """
    coordinator = entry.runtime_data
    entities: list[DominionSCSensor] = []

    dominionsc_data = coordinator.data
    accounts_data = dominionsc_data.accounts
    forecast = dominionsc_data.forecast
    service_addr_account_no = dominionsc_data.service_addr_account_no
    clean_addr = clean_service_addr(service_addr_account_no)

    # One HA device per service address. All sensors (electric, gas, billing)
    # are grouped under this device in the device registry.
    device_id = f"{DOMAIN}_{clean_addr}"
    device = DeviceInfo(
        identifiers={(DOMAIN, device_id)},
        name=f"{service_addr_account_no}",
        manufacturer="Dominion Energy SC",
        entry_type=DeviceEntryType.SERVICE,
    )

    # Register per-account sensors (e.g. last_changed for ELECTRIC, GAS).
    for account in accounts_data:
        entities.extend(
            DominionSCSensor(
                coordinator,
                sensor,
                account,
                device,
                device_id,
            )
            for sensor in ACCOUNT_SENSORS
        )

    # Register billing sensors only when forecast data is available.
    # The forecast can be None if the API call failed or the account lacks it.
    if forecast is not None:
        entities.extend(
            DominionSCSensor(
                coordinator,
                sensor,
                "billing",
                device,
                device_id,
            )
            for sensor in BILLING_SENSORS
        )

    # Electric usage this cycle: any plan, since it only needs the statistics.
    if "ELECTRIC" in accounts_data:
        entities.append(
            DominionSCSensor(
                coordinator,
                ELECTRIC_CYCLE_USAGE_SENSOR,
                "billing",
                device,
                device_id,
            )
        )

    # Gas usage this cycle: any gas plan, since it only needs the statistics.
    if "GAS" in accounts_data:
        entities.append(
            DominionSCSensor(
                coordinator,
                GAS_CYCLE_USAGE_SENSOR,
                "billing",
                device,
                device_id,
            )
        )

    # Register gas cost sensor when the user has a GAS account and has chosen a
    # gas rate plan. The sensor returns None (unavailable) until the first gas
    # cost statistics are committed to the recorder — registering it based on
    # options rather than data ensures it appears immediately on a fresh install
    # rather than requiring a reload after the first poll cycle.
    gas_cost_mode = entry.options.get(CONF_GAS_COST_MODE, COST_MODE_NONE)
    if "GAS" in accounts_data and gas_cost_mode != COST_MODE_NONE:
        entities.append(
            DominionSCSensor(
                coordinator,
                GAS_COST_SENSOR,
                "billing",
                device,
                device_id,
            )
        )

    rate_entities: list[DominionSCRateSensor] = []
    cost_mode, _, _ = _resolve_cost_config(entry.options)
    if "ELECTRIC" in accounts_data and cost_mode != COST_MODE_NONE:
        rate_entities.append(DominionSCRateSensor(coordinator, ELECTRIC_RATE_SENSOR, device, device_id, gas=False))
        if cost_mode in TIERED_COST_MODES:
            rate_entities.append(DominionSCRateTierSensor(coordinator, ELECTRIC_TIER_SENSOR, device, device_id, gas=False))
        if cost_mode in TOU_COST_MODES:
            rate_entities.append(DominionSCRatePeriodSensor(coordinator, ELECTRIC_PERIOD_SENSOR, device, device_id, gas=False))
    if "GAS" in accounts_data and gas_cost_mode != COST_MODE_NONE:
        rate_entities.append(DominionSCRateSensor(coordinator, GAS_RATE_SENSOR, device, device_id, gas=True))

    async_add_entities([*entities, *rate_entities])


class DominionSCSensor(CoordinatorEntity[DominionSCCoordinator], SensorEntity):
    """
    A single DominionSC sensor entity backed by the shared coordinator.

    Inherits from :class:`~homeassistant.helpers.update_coordinator.CoordinatorEntity`
    so it automatically re-renders whenever the coordinator publishes new data,
    and from :class:`~homeassistant.components.sensor.SensorEntity` for the
    standard HA sensor contract.

    The actual value extraction is delegated to the ``value_fn`` in the
    entity's description, keeping this class generic.
    """

    _attr_has_entity_name = True
    entity_description: DominionSCAccountSensorDescription | DominionSCBillingSensorDescription

    def __init__(
        self,
        coordinator: DominionSCCoordinator,
        description: DominionSCAccountSensorDescription | DominionSCBillingSensorDescription,
        account: str,
        device: DeviceInfo,
        device_id: str,
    ) -> None:
        """
        Initialize a DominionSC sensor.

        Args:
            coordinator: The shared data coordinator for this config entry.
            description: The sensor descriptor (key, device class, value_fn…).
            account:     Account type this sensor belongs to (``"ELECTRIC"``,
                         ``"GAS"``, or ``"billing"`` for shared billing sensors).
            device:      HA DeviceInfo shared by all sensors on this service address.
            device_id:   String identifier for the device, used to build a
                         globally unique entity ``unique_id``.

        """
        super().__init__(coordinator)
        self.entity_description = description
        # unique_id must be stable across restarts and globally unique within HA.
        self._attr_unique_id = f"{device_id}_{account}_{description.key}"
        self._attr_device_info = device
        # ``account`` is injected into translation strings so the sensor's
        # display name reads e.g. "Electric last changed" or "Gas last changed".
        self._attr_translation_placeholders = {"account": account.title()}
        self.account = account

    async def async_added_to_hass(self) -> None:
        """Re-evaluate date-dependent sensors just after local midnight."""
        await super().async_added_to_hass()
        description = self.entity_description
        if isinstance(description, DominionSCBillingSensorDescription) and description.refresh_daily:

            @callback
            def _tick(_now: datetime) -> None:
                self.async_write_ha_state()

            self.async_on_remove(async_track_time_change(self.hass, _tick, hour=0, minute=0, second=5))

    @property
    def native_value(self) -> StateType | date | datetime:
        """
        Return the current sensor value.

        Dispatches to either the shared coordinator data (for billing sensors)
        or the per-account data slice (for account sensors) based on
        ``self.account``, then delegates to ``entity_description.value_fn``
        for the actual value extraction.
        """
        coordinator_data = self.coordinator.data
        description = self.entity_description

        if isinstance(description, DominionSCBillingSensorDescription):
            # Billing sensors operate on the full coordinator data snapshot
            # (they read from coordinator_data.forecast).
            return description.value_fn(coordinator_data)

        # Account sensors operate on the per-account data slice.
        return description.value_fn(coordinator_data.accounts[self.account])

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return explanatory attributes for billing sensors that define them."""
        description = self.entity_description
        if not isinstance(description, DominionSCBillingSensorDescription) or description.attrs_fn is None:
            return None
        return description.attrs_fn(self.coordinator.data)

    @property
    def last_reset(self) -> datetime | None:
        """
        Return when a TOTAL sensor's value last reset to zero.

        Only populated for sensors that supply a ``last_reset_fn`` in their
        descriptor (currently ``cost_to_date``, which resets at the start of
        each billing cycle). HA uses this to correctly detect the monthly reset
        and avoid misclassifying the drop as a negative delta.
        """
        description = self.entity_description
        if not isinstance(description, DominionSCBillingSensorDescription) or description.last_reset_fn is None:
            return None
        return description.last_reset_fn(self.coordinator.data)


class DominionSCRateSensor(CoordinatorEntity[DominionSCCoordinator], SensorEntity):
    """
    The price per unit currently in effect for the selected rate plan.

    Unlike the other sensors this one is derived rather than fetched: the plan
    comes from the entry options, the tier from the coordinator's cycle usage,
    and the time-of-use period / season from the clock. A per-minute timer
    re-evaluates it so the state tracks period changes between polls.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: DominionSCCoordinator,
        description: SensorEntityDescription,
        device: DeviceInfo,
        device_id: str,
        *,
        gas: bool,
    ) -> None:
        """Initialize the rate sensor for electric (``gas=False``) or gas."""
        super().__init__(coordinator)
        self.entity_description = description
        self._gas = gas
        self._attr_unique_id = f"{device_id}_{'GAS' if gas else 'ELECTRIC'}_{description.key}"
        self._attr_device_info = device

    def _current(self) -> CurrentRate | None:
        options = self.coordinator.config_entry.options
        now = dt_util.now()
        if self._gas:
            # Gas plans are flat; usage is irrelevant.
            mode, plan = _resolve_gas_cost_config(options)
            return resolve_current_rate(mode, 0.0, plan, now, None)
        mode, fixed_rate, plan = _resolve_cost_config(options)
        return resolve_current_rate(mode, fixed_rate, plan, now, self.coordinator.data.electric_cycle_kwh)

    def _refresh_rate(self) -> None:
        """
        Recompute value and attributes together from a single clock reading.

        Computing them in one place keeps the state and its ``period`` / ``tier``
        attributes consistent at a TOU boundary.
        """
        current = self._current()
        self._attr_native_value = None if current is None else current.price
        self._attr_extra_state_attributes = None if current is None else current.attributes

    @callback
    def _handle_coordinator_update(self) -> None:
        """Pick up new cycle usage (tier) after each poll."""
        self._refresh_rate()
        super()._handle_coordinator_update()

    async def async_added_to_hass(self) -> None:
        """Compute the initial rate and re-evaluate it every minute."""
        await super().async_added_to_hass()
        self._refresh_rate()

        @callback
        def _tick(_now: datetime) -> None:
            self._refresh_rate()
            self.async_write_ha_state()

        self.async_on_remove(async_track_time_change(self.hass, _tick, second=0))


class DominionSCRatePeriodSensor(DominionSCRateSensor):
    """
    The time-of-use period currently in effect (``on_peak`` and so on).

    Shares the rate sensor's clock-driven refresh, so the state changes at the
    TOU boundary rather than at the next poll. The state is ``None`` (unknown)
    when the plan has no period at this moment.
    """

    def _refresh_rate(self) -> None:
        """Recompute the period from the same quote the rate sensor uses."""
        current = self._current()
        period = None if current is None else current.attributes.get("period")
        # HA rejects an ENUM state outside ``options``; a period name the library
        # adds later reports unknown instead of failing every minute.
        if period not in (self.entity_description.options or ()):
            period = None
        self._attr_native_value = period
        self._attr_extra_state_attributes = None if current is None else {"price": current.price}


class DominionSCRateTierSensor(DominionSCRateSensor):
    """
    The usage tier currently in force (for example ``First 800 kWh``).

    Re-evaluated on the rate sensor's clock tick, so a season change that moves
    the tier boundaries shows up at once. The state is ``None`` (unknown) for a
    plan with no tier; ``kwh_to_next_tier`` is only reported once the cycle usage
    is known and the tier has a ceiling.
    """

    def _refresh_rate(self) -> None:
        """Recompute the tier and its headroom from the same quote the rate sensor uses."""
        current = self._current()
        attrs = {} if current is None else current.attributes
        self._attr_native_value = attrs.get("tier")
        extra: dict[str, Any] = {}
        if attrs.get("tier") is not None:
            extra = {key: attrs[key] for key in ("tier_upper_bound", "tier_usage_known", "cycle_usage") if key in attrs}
            bound, used = attrs.get("tier_upper_bound"), attrs.get("cycle_usage")
            if bound is not None and used is not None:
                extra["kwh_to_next_tier"] = round(max(bound - used, 0.0), 3)
        self._attr_extra_state_attributes = extra or None
