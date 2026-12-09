"""Tests for current_rate.resolve_current_rate and the rate sensors."""

from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.dominionsc.const import (
    CONF_COST_MODE,
    CONF_GAS_COST_MODE,
    COST_MODE_FIXED,
    COST_MODE_NONE,
    COST_MODE_RATE_2,
    COST_MODE_RATE_5,
    COST_MODE_RATE_8,
    COST_MODE_RATE_32S,
    DOMAIN,
)
from custom_components.dominionsc.current_rate import CurrentRate, resolve_current_rate
from custom_components.dominionsc.rates import GAS_RATE_PLAN_REGISTRY, RATE_PLAN_REGISTRY
from custom_components.dominionsc.sensor import DominionSCRateSensor, async_setup_entry

_TZ = ZoneInfo("America/New_York")
_SUMMER_NOON = datetime(2026, 7, 15, 12, 0, tzinfo=_TZ)
_WINTER_NIGHT = datetime(2026, 1, 15, 2, 0, tzinfo=_TZ)


def test_none_and_unknown_have_no_rate() -> None:
    assert resolve_current_rate(COST_MODE_NONE, 0.1, None, _SUMMER_NOON, 0) is None
    assert resolve_current_rate("bogus", 0.1, None, _SUMMER_NOON, 0) is None


def test_fixed_rate() -> None:
    result = resolve_current_rate(COST_MODE_FIXED, 0.123, None, _SUMMER_NOON, None)
    assert result is not None
    assert result.price == pytest.approx(0.123)


@pytest.mark.parametrize(
    ("when", "usage", "tier", "price"),
    [
        (_SUMMER_NOON, 10.0, "First 800 kWh", 0.15878),
        (_SUMMER_NOON, 799.9, "First 800 kWh", 0.15878),
        (_SUMMER_NOON, 800.0, "Over 800 kWh", 0.17442),
        # Winter is a declining block: the second tier is cheaper.
        (datetime(2026, 12, 15, 2, 0, tzinfo=_TZ), 5000.0, "Over 800 kWh", 0.15253),
        # Before 2026-07-01 the superseded tariff period applies.
        (_WINTER_NIGHT, 5000.0, "Over 800 kWh", 0.14045),
    ],
)
def test_tiered_picks_tier_from_cycle_usage(when: datetime, usage: float, tier: str, price: float) -> None:
    plan = RATE_PLAN_REGISTRY[COST_MODE_RATE_8]
    result = resolve_current_rate(COST_MODE_RATE_8, 0, plan, when, usage)
    assert result is not None
    assert result.attributes["tier"] == tier
    assert result.price == pytest.approx(price)
    assert result.attributes["tier_usage_known"] is True
    assert result.attributes["cycle_usage"] == pytest.approx(usage)


def test_tiered_unknown_usage_uses_first_tier() -> None:
    plan = RATE_PLAN_REGISTRY[COST_MODE_RATE_8]
    unknown = resolve_current_rate(COST_MODE_RATE_8, 0, plan, _SUMMER_NOON, None)
    first = resolve_current_rate(COST_MODE_RATE_8, 0, plan, _SUMMER_NOON, 0.0)
    assert unknown is not None
    assert first is not None
    assert unknown.price == first.price
    assert unknown.attributes["tier_usage_known"] is False


@pytest.mark.parametrize(
    ("when", "period"),
    [
        (datetime(2026, 7, 15, 16, 0, tzinfo=_TZ), "on_peak"),  # window start is inclusive
        (datetime(2026, 7, 15, 19, 59, tzinfo=_TZ), "on_peak"),
        (datetime(2026, 7, 15, 20, 0, tzinfo=_TZ), "off_peak"),  # window end is exclusive
        (datetime(2026, 7, 15, 2, 0, tzinfo=_TZ), "super_off_peak"),
        (datetime(2026, 1, 15, 7, 0, tzinfo=_TZ), "on_peak"),  # winter morning peak
        # Winter 12-3 PM super-off-peak exists only in the July 2026 tariff...
        (datetime(2026, 12, 15, 13, 0, tzinfo=_TZ), "super_off_peak"),
        # ...the 2025 tariff in force on 2026-01-15 has no midday window.
        (datetime(2026, 1, 15, 13, 0, tzinfo=_TZ), "off_peak"),
        # The July 2026 tariff applies on-peak every day, weekends included.
        (datetime(2026, 7, 18, 17, 0, tzinfo=_TZ), "on_peak"),
        # The 2025 tariff limits on-peak to weekdays excluding holidays.
        (datetime(2025, 7, 19, 17, 0, tzinfo=_TZ), "off_peak"),  # Saturday
        (datetime(2025, 9, 1, 17, 0, tzinfo=_TZ), "off_peak"),  # Labor Day
        (datetime(2025, 7, 21, 17, 0, tzinfo=_TZ), "on_peak"),  # Monday
        # 21:00 UTC in July is 17:00 Eastern -> on-peak; local conversion matters.
        (datetime(2026, 7, 15, 21, 0, tzinfo=ZoneInfo("UTC")), "on_peak"),
    ],
)
def test_time_of_use_period(when: datetime, period: str) -> None:
    plan = RATE_PLAN_REGISTRY[COST_MODE_RATE_5]
    result = resolve_current_rate(COST_MODE_RATE_5, 0, plan, when, None)
    assert result is not None
    assert result.attributes["period"] == period


def test_tariff_period_chosen_by_local_date() -> None:
    """02:00 UTC on 2026-07-01 is still 2026-06-30 in Eastern time, under the 2025 tariff."""
    plan = RATE_PLAN_REGISTRY[COST_MODE_RATE_5]
    result = resolve_current_rate(COST_MODE_RATE_5, 0, plan, datetime(2026, 7, 1, 2, 0, tzinfo=ZoneInfo("UTC")), None)
    assert result is not None
    assert result.attributes["period"] == "off_peak"
    assert result.price == pytest.approx(0.13701)  # RATE_5_2025 off-peak, not RATE_5's 0.15074


def test_uncatalogued_tou_plan_library_cannot_price_is_none() -> None:
    """A plan outside the library catalog is used as given; an unpriceable moment yields None."""
    from datetime import date, time
    from decimal import Decimal

    from dominionsc import Commodity, Season, TimeOfUseCharge, TimeOfUsePeriod, TimeWindow
    from dominionsc.models import RatePlan

    plan = RatePlan(
        code="test_no_fallback",
        name="No Fallback",
        commodity=Commodity.ELECTRICITY,
        effective_from=date(2026, 7, 1),
        effective_to=None,
        charges=(
            TimeOfUseCharge(
                name="Energy",
                periods_by_season={
                    Season.SUMMER: (TimeOfUsePeriod("late", Decimal("0.10"), (TimeWindow(time(22), time(23)),)),),
                    Season.WINTER: (),
                },
            ),
        ),
    )
    hit = resolve_current_rate(COST_MODE_RATE_5, 0, plan, datetime(2026, 7, 15, 22, 30, tzinfo=_TZ), None)
    assert hit is not None
    assert hit.attributes["period"] == "late"
    assert resolve_current_rate(COST_MODE_RATE_5, 0, plan, _SUMMER_NOON, None) is None
    assert resolve_current_rate(COST_MODE_RATE_5, 0, plan, datetime(2026, 6, 1, tzinfo=_TZ), None) is None


def test_flat_electric_and_gas() -> None:
    elec = resolve_current_rate(COST_MODE_RATE_2, 0, RATE_PLAN_REGISTRY[COST_MODE_RATE_2], _WINTER_NIGHT, None)
    gas = resolve_current_rate(COST_MODE_RATE_32S, 0, GAS_RATE_PLAN_REGISTRY[COST_MODE_RATE_32S], _WINTER_NIGHT, None)
    assert elec is not None
    assert gas is not None
    assert elec.price > 0
    assert gas.price > 0


def test_flat_plans_report_season_and_constant_price() -> None:
    """Flat plans price the same all year but still report the season, like every plan."""
    # Both dates sit inside the current tariff period (from 2026-07-01).
    summer = datetime(2026, 8, 15, 12, tzinfo=_TZ)
    winter = datetime(2027, 1, 15, 2, tzinfo=_TZ)
    for mode, registry in ((COST_MODE_RATE_2, RATE_PLAN_REGISTRY), (COST_MODE_RATE_32S, GAS_RATE_PLAN_REGISTRY)):
        plan = registry[mode]
        summer_rate = resolve_current_rate(mode, 0, plan, summer, None)
        winter_rate = resolve_current_rate(mode, 0, plan, winter, None)
        assert summer_rate is not None
        assert winter_rate is not None
        assert summer_rate.attributes["season"] == "summer"
        assert winter_rate.attributes["season"] == "winter"
        assert summer_rate.price == winter_rate.price


def test_before_any_tariff_period_is_none() -> None:
    plan = RATE_PLAN_REGISTRY[COST_MODE_RATE_8]
    assert resolve_current_rate(COST_MODE_RATE_8, 0, plan, datetime(1990, 1, 1, tzinfo=_TZ), 0) is None


def _coord(options: dict, accounts: dict) -> MagicMock:
    coord = MagicMock()
    coord.config_entry.options = options
    coord.data.service_addr_account_no = "123-456"
    coord.data.accounts = accounts
    coord.data.forecast = None
    coord.data.gas_cost_to_date = None
    coord.data.electric_cycle_kwh = 10.0
    return coord


async def test_setup_registers_rate_sensors(hass: HomeAssistant) -> None:
    options = {CONF_COST_MODE: COST_MODE_RATE_8, CONF_GAS_COST_MODE: COST_MODE_RATE_32S}
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=options)
    entry.add_to_hass(hass)
    entry.runtime_data = _coord(options, {"ELECTRIC": MagicMock(), "GAS": MagicMock()})
    add = MagicMock()
    await async_setup_entry(hass, entry, add)
    keys = {e.entity_description.key for e in add.call_args[0][0]}
    assert {"current_electric_rate", "current_gas_rate"} <= keys


async def test_setup_skips_rate_sensors_when_none(hass: HomeAssistant) -> None:
    options = {CONF_COST_MODE: COST_MODE_NONE, CONF_GAS_COST_MODE: COST_MODE_NONE}
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=options)
    entry.add_to_hass(hass)
    entry.runtime_data = _coord(options, {"ELECTRIC": MagicMock(), "GAS": MagicMock()})
    add = MagicMock()
    await async_setup_entry(hass, entry, add)
    assert not any(isinstance(e, DominionSCRateSensor) for e in add.call_args[0][0])


def test_rate_sensor_value_and_attributes() -> None:
    from custom_components.dominionsc.sensor import ELECTRIC_RATE_SENSOR

    coord = _coord({CONF_COST_MODE: COST_MODE_FIXED, "fixed_rate": 0.2}, {"ELECTRIC": MagicMock()})
    sensor = DominionSCRateSensor(coord, ELECTRIC_RATE_SENSOR, MagicMock(), "dominionsc_x", gas=False)
    sensor._refresh_rate()
    assert sensor.native_value == pytest.approx(0.2)
    assert sensor.extra_state_attributes == {"plan": "Fixed Rate"}


async def test_cycle_kwh_sums_change_in_kwh(hass: HomeAssistant) -> None:
    from datetime import date
    from unittest.mock import AsyncMock, patch

    from custom_components.dominionsc.coordinator import DominionSCCoordinator

    entry = MockConfigEntry(domain=DOMAIN, data={"username": "u", "password": "p"}, options={CONF_COST_MODE: COST_MODE_RATE_8})
    entry.add_to_hass(hass)
    with (
        patch("custom_components.dominionsc.coordinator.create_cookie_jar", return_value=MagicMock()),
        patch("custom_components.dominionsc.coordinator.async_create_clientsession", return_value=MagicMock()),
    ):
        coord = DominionSCCoordinator(hass, entry)
    forecast = MagicMock(start_date=date(2026, 7, 1))
    rows = {"dominionsc:123_electric_energy_consumption": [{"change": 1500.0}, {"change": 500.0}, {"change": None}]}
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(return_value=rows)
    with (
        patch("custom_components.dominionsc.coordinator.get_instance", return_value=instance),
        patch(
            "custom_components.dominionsc.coordinator._build_statistic_ids",
            return_value=("dominionsc:123_electric_energy_consumption", "c", "n"),
        ),
    ):
        assert await coord._async_electric_cycle_kwh("123", ["ELECTRIC"], forecast) == pytest.approx(2.0)
        instance.async_add_executor_job = AsyncMock(return_value={})
        assert await coord._async_electric_cycle_kwh("123", ["ELECTRIC"], forecast) is None
    # Non-tiered plans are summed too: the usage sensor needs it on every plan.
    entry2 = MockConfigEntry(domain=DOMAIN, data={}, options={CONF_COST_MODE: COST_MODE_RATE_5})
    coord.config_entry = entry2
    instance.async_add_executor_job = AsyncMock(return_value=rows)
    with (
        patch("custom_components.dominionsc.coordinator.get_instance", return_value=instance),
        patch(
            "custom_components.dominionsc.coordinator._build_statistic_ids",
            return_value=("dominionsc:123_electric_energy_consumption", "c", "n"),
        ),
    ):
        assert await coord._async_electric_cycle_kwh("123", ["ELECTRIC"], forecast) == pytest.approx(2.0)
    # No electric account, or no forecast (so no cycle start): nothing to sum.
    assert await coord._async_electric_cycle_kwh("123", ["GAS"], forecast) is None
    assert await coord._async_electric_cycle_kwh("123", ["ELECTRIC"], None) is None
    # Gas usage is summed in ft3, with no unit conversion.
    gas_rows = {"dominionsc:123_gas_energy_consumption": [{"change": 12.0}, {"change": 3.5}]}
    instance.async_add_executor_job = AsyncMock(return_value=gas_rows)
    with (
        patch("custom_components.dominionsc.coordinator.get_instance", return_value=instance),
        patch(
            "custom_components.dominionsc.coordinator._build_statistic_ids",
            return_value=("dominionsc:123_gas_energy_consumption", "c", "n"),
        ),
    ):
        assert await coord._async_gas_cycle_usage("123", ["GAS"], forecast) == pytest.approx(15.5)
    assert await coord._async_gas_cycle_usage("123", ["ELECTRIC"], forecast) is None


async def test_gas_cycle_cost_sums_change_since_cycle_start(hass: HomeAssistant) -> None:
    """Only this cycle's gas cost is summed, not the statistic's lifetime total."""
    from datetime import date
    from unittest.mock import AsyncMock, patch

    from custom_components.dominionsc.coordinator import DominionSCCoordinator

    options = {CONF_GAS_COST_MODE: COST_MODE_RATE_32S}
    entry = MockConfigEntry(domain=DOMAIN, data={"username": "u", "password": "p"}, options=options)
    entry.add_to_hass(hass)
    with (
        patch("custom_components.dominionsc.coordinator.create_cookie_jar", return_value=MagicMock()),
        patch("custom_components.dominionsc.coordinator.async_create_clientsession", return_value=MagicMock()),
    ):
        coord = DominionSCCoordinator(hass, entry)
    forecast = MagicMock(start_date=date(2026, 7, 1))
    cost_id = "dominionsc:123_gas_energy_cost"
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(return_value={cost_id: [{"change": 12.25}, {"change": 3.5}, {"change": None}]})
    with patch("custom_components.dominionsc.coordinator.get_instance", return_value=instance):
        assert await coord._async_gas_cycle_cost("123", ["GAS"], forecast) == pytest.approx(15.75)
        args = instance.async_add_executor_job.call_args.args
        assert args[2].date() == date(2026, 7, 1)
        assert args[4] == {cost_id}
        instance.async_add_executor_job = AsyncMock(return_value={})
        assert await coord._async_gas_cycle_cost("123", ["GAS"], forecast) is None
    # No gas account, no forecast, or no gas plan: nothing to report.
    assert await coord._async_gas_cycle_cost("123", ["ELECTRIC"], forecast) is None
    assert await coord._async_gas_cycle_cost("123", ["GAS"], None) is None
    coord.config_entry = MockConfigEntry(domain=DOMAIN, data={}, options={CONF_GAS_COST_MODE: COST_MODE_NONE})
    assert await coord._async_gas_cycle_cost("123", ["GAS"], forecast) is None


async def test_rate_sensor_updates_on_tick_and_poll(hass: HomeAssistant) -> None:
    """The entity recomputes on the minute timer and on coordinator updates."""
    from datetime import timedelta
    from unittest.mock import patch

    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from custom_components.dominionsc.sensor import ELECTRIC_RATE_SENSOR

    coord = _coord({CONF_COST_MODE: COST_MODE_RATE_8}, {"ELECTRIC": MagicMock()})
    coord.data.electric_cycle_kwh = 10.0
    sensor = DominionSCRateSensor(coord, ELECTRIC_RATE_SENSOR, MagicMock(), "dominionsc_x", gas=False)
    sensor.hass = hass
    sensor.entity_id = "sensor.test_rate"
    with patch.object(sensor, "async_write_ha_state") as write:
        await sensor.async_added_to_hass()
        assert sensor.extra_state_attributes["tier"] == "First 800 kWh"

        coord.data.electric_cycle_kwh = 900.0
        sensor._handle_coordinator_update()
        assert sensor.extra_state_attributes["tier"] == "Over 800 kWh"

        write.reset_mock()
        async_fire_time_changed(hass, dt_util.utcnow().replace(second=0) + timedelta(minutes=1))
        await hass.async_block_till_done()
        assert write.called


def test_gas_rate_sensor_reports_per_therm_price() -> None:
    from custom_components.dominionsc.sensor import GAS_RATE_SENSOR

    coord = _coord({CONF_GAS_COST_MODE: COST_MODE_RATE_32S}, {"GAS": MagicMock()})
    sensor = DominionSCRateSensor(coord, GAS_RATE_SENSOR, MagicMock(), "dominionsc_x", gas=True)
    sensor._refresh_rate()
    assert sensor.native_value == pytest.approx(2.04149)
    assert sensor.extra_state_attributes["plan_code"] == COST_MODE_RATE_32S


# --- Tier 1 sensors: cycle usage, days remaining, forecast delta, TOU period ---


def _forecast_data(**forecast_kwargs: object) -> MagicMock:
    from datetime import date

    data = MagicMock()
    defaults = {
        "start_date": date(2026, 11, 1),
        "end_date": date(2026, 12, 1),
        "forecasted_cost": 120.0,
        "typical_cost": 100.0,
    }
    data.forecast = MagicMock(**{**defaults, **forecast_kwargs})
    data.electric_cycle_kwh = 321.5
    return data


def test_days_remaining_counts_to_end_date_and_clamps() -> None:
    from datetime import datetime
    from unittest.mock import patch

    from custom_components.dominionsc.sensor import _days_remaining

    data = _forecast_data()
    with patch("custom_components.dominionsc.sensor.dt_util.now", return_value=datetime(2026, 11, 27, 9, tzinfo=_TZ)):
        assert _days_remaining(data) == 4
    with patch("custom_components.dominionsc.sensor.dt_util.now", return_value=datetime(2026, 12, 1, 9, tzinfo=_TZ)):
        assert _days_remaining(data) == 0
    # Past the projected end before the next poll brings the new cycle: never negative.
    with patch("custom_components.dominionsc.sensor.dt_util.now", return_value=datetime(2026, 12, 3, 9, tzinfo=_TZ)):
        assert _days_remaining(data) == 0
    data.forecast = None
    assert _days_remaining(data) is None


def test_forecast_vs_typical_delta_and_missing_baseline() -> None:
    from custom_components.dominionsc.sensor import _forecast_vs_typical

    assert _forecast_vs_typical(_forecast_data()) == pytest.approx(20.0)
    assert _forecast_vs_typical(_forecast_data(forecasted_cost=80.0)) == pytest.approx(-20.0)
    # No prior-year figure from Dominion -> unavailable, not a misleading zero.
    assert _forecast_vs_typical(_forecast_data(typical_cost=None)) is None
    no_forecast = MagicMock()
    no_forecast.forecast = None
    assert _forecast_vs_typical(no_forecast) is None


def test_cycle_usage_sensor_value_and_last_reset() -> None:
    from custom_components.dominionsc.sensor import ELECTRIC_CYCLE_USAGE_SENSOR, DominionSCSensor

    coord = MagicMock()
    coord.data = _forecast_data()
    sensor = DominionSCSensor(coord, ELECTRIC_CYCLE_USAGE_SENSOR, "billing", MagicMock(), "dominionsc_x")
    assert sensor.native_value == pytest.approx(321.5)
    reset = sensor.last_reset
    assert reset is not None
    assert reset.tzinfo is not None
    assert (reset.year, reset.month, reset.day, reset.hour) == (2026, 11, 1, 0)
    coord.data.forecast = None
    assert sensor.last_reset is None


async def test_setup_registers_cycle_usage_for_electric_only(hass: HomeAssistant) -> None:
    options = {CONF_COST_MODE: COST_MODE_NONE, CONF_GAS_COST_MODE: COST_MODE_NONE}
    for accounts, expected in (({"ELECTRIC": MagicMock()}, True), ({"GAS": MagicMock()}, False)):
        entry = MockConfigEntry(domain=DOMAIN, data={}, options=options)
        entry.add_to_hass(hass)
        entry.runtime_data = _coord(options, accounts)
        add = MagicMock()
        await async_setup_entry(hass, entry, add)
        keys = {e.entity_description.key for e in add.call_args[0][0]}
        assert ("electric_cycle_usage" in keys) is expected


async def test_days_remaining_sensor_refreshes_after_midnight(hass: HomeAssistant) -> None:
    from datetime import timedelta
    from unittest.mock import patch

    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from custom_components.dominionsc.sensor import BILLING_SENSORS, DominionSCSensor

    description = next(d for d in BILLING_SENSORS if d.key == "days_remaining")
    coord = MagicMock()
    coord.data = _forecast_data()
    sensor = DominionSCSensor(coord, description, "billing", MagicMock(), "dominionsc_x")
    sensor.hass = hass
    sensor.entity_id = "sensor.test_days"
    with patch.object(sensor, "async_write_ha_state") as write:
        await sensor.async_added_to_hass()
        write.reset_mock()
        now = dt_util.now()
        midnight = now.replace(hour=0, minute=0, second=5, microsecond=0) + timedelta(days=1)
        async_fire_time_changed(hass, midnight)
        await hass.async_block_till_done()
        assert write.called

    # A non-daily sensor registers no timer and does not blow up.
    other = DominionSCSensor(
        coord, next(d for d in BILLING_SENSORS if d.key == "cost_to_date"), "billing", MagicMock(), "dominionsc_x"
    )
    other.hass = hass
    other.entity_id = "sensor.test_cost"
    await other.async_added_to_hass()


async def test_setup_registers_period_sensor_for_tou_plans_only(hass: HomeAssistant) -> None:
    from custom_components.dominionsc.const import COST_MODE_RATE_7
    from custom_components.dominionsc.sensor import DominionSCRatePeriodSensor

    for mode, expected in ((COST_MODE_RATE_5, True), (COST_MODE_RATE_7, True), (COST_MODE_RATE_8, False)):
        options = {CONF_COST_MODE: mode, CONF_GAS_COST_MODE: COST_MODE_NONE}
        entry = MockConfigEntry(domain=DOMAIN, data={}, options=options)
        entry.add_to_hass(hass)
        entry.runtime_data = _coord(options, {"ELECTRIC": MagicMock()})
        add = MagicMock()
        await async_setup_entry(hass, entry, add)
        found = any(isinstance(e, DominionSCRatePeriodSensor) for e in add.call_args[0][0])
        assert found is expected, mode


def test_period_sensor_reports_period_and_unknown() -> None:
    from datetime import datetime
    from unittest.mock import patch

    from custom_components.dominionsc.sensor import ELECTRIC_PERIOD_SENSOR, DominionSCRatePeriodSensor

    coord = _coord({CONF_COST_MODE: COST_MODE_RATE_5}, {"ELECTRIC": MagicMock()})
    sensor = DominionSCRatePeriodSensor(coord, ELECTRIC_PERIOD_SENSOR, MagicMock(), "dominionsc_x", gas=False)
    # A summer weekday at 6pm local falls in the on-peak window of Rate 5.
    with patch("custom_components.dominionsc.sensor.dt_util.now", return_value=datetime(2026, 7, 15, 18, 0, tzinfo=_TZ)):
        sensor._refresh_rate()
    assert sensor.native_value == "on_peak"
    assert sensor.extra_state_attributes["price"] > 0
    # A period name outside the enum options reports unknown rather than a
    # state HA would reject.
    from custom_components.dominionsc.current_rate import CurrentRate

    with patch.object(sensor, "_current", return_value=CurrentRate(0.1, {"period": "shoulder"})):
        sensor._refresh_rate()
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {"price": 0.1}
    # Pre-tariff moment: no quote -> unknown state, no attributes.
    with patch("custom_components.dominionsc.sensor.dt_util.now", return_value=datetime(1990, 1, 1, tzinfo=_TZ)):
        sensor._refresh_rate()
    assert sensor.native_value is None
    assert sensor.extra_state_attributes is None
    # Flat plan: a rate but no period -> unknown state.
    coord = _coord({CONF_COST_MODE: COST_MODE_FIXED, "fixed_rate": 0.2}, {"ELECTRIC": MagicMock()})
    sensor = DominionSCRatePeriodSensor(coord, ELECTRIC_PERIOD_SENSOR, MagicMock(), "dominionsc_x", gas=False)
    sensor._refresh_rate()
    assert sensor.native_value is None


# --- Tier 2 sensors: data through, gas cycle usage, usage tier ---


def test_data_through_and_gas_usage_sensors() -> None:
    from datetime import date

    from custom_components.dominionsc.sensor import BILLING_SENSORS, GAS_CYCLE_USAGE_SENSOR, DominionSCSensor

    coord = MagicMock()
    coord.data = _forecast_data(current_date=date(2026, 11, 26))
    coord.data.gas_cycle_usage = 42.0
    through = next(d for d in BILLING_SENSORS if d.key == "data_through")
    assert DominionSCSensor(coord, through, "billing", MagicMock(), "dominionsc_x").native_value == date(2026, 11, 26)
    gas = DominionSCSensor(coord, GAS_CYCLE_USAGE_SENSOR, "billing", MagicMock(), "dominionsc_x")
    assert gas.native_value == pytest.approx(42.0)
    assert gas.last_reset is not None
    coord.data.forecast = None
    assert through.value_fn(coord.data) is None


async def test_setup_registers_gas_usage_and_tier_sensors(hass: HomeAssistant) -> None:
    cases = (
        (COST_MODE_RATE_8, {"GAS": MagicMock()}, True),
        (COST_MODE_RATE_5, {"ELECTRIC": MagicMock()}, False),
        (COST_MODE_NONE, {"ELECTRIC": MagicMock()}, False),
    )
    for mode, accounts, gas_usage in cases:
        options = {CONF_COST_MODE: mode, CONF_GAS_COST_MODE: COST_MODE_NONE}
        entry = MockConfigEntry(domain=DOMAIN, data={}, options=options)
        entry.add_to_hass(hass)
        entry.runtime_data = _coord(options, accounts)
        add = MagicMock()
        await async_setup_entry(hass, entry, add)
        keys = {e.entity_description.key for e in add.call_args[0][0]}
        assert ("gas_cycle_usage" in keys) is gas_usage
        assert "current_electric_tier" not in keys
    # Rate 8 with an electric account gets the tier sensor.
    options = {CONF_COST_MODE: COST_MODE_RATE_8, CONF_GAS_COST_MODE: COST_MODE_NONE}
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=options)
    entry.add_to_hass(hass)
    entry.runtime_data = _coord(options, {"ELECTRIC": MagicMock()})
    add = MagicMock()
    await async_setup_entry(hass, entry, add)
    assert "current_electric_tier" in {e.entity_description.key for e in add.call_args[0][0]}


def test_tier_sensor_reports_tier_and_headroom() -> None:
    from custom_components.dominionsc.sensor import ELECTRIC_TIER_SENSOR, DominionSCRateTierSensor

    coord = _coord({CONF_COST_MODE: COST_MODE_RATE_8}, {"ELECTRIC": MagicMock()})
    sensor = DominionSCRateTierSensor(coord, ELECTRIC_TIER_SENSOR, MagicMock(), "dominionsc_x", gas=False)

    def quote(attrs: dict) -> CurrentRate:
        return CurrentRate(0.1, attrs)

    with patch.object(
        sensor,
        "_current",
        return_value=quote({"tier": "First 800 kWh", "tier_upper_bound": 800.0, "tier_usage_known": True, "cycle_usage": 300.0}),
    ):
        sensor._refresh_rate()
    assert sensor.native_value == "First 800 kWh"
    assert sensor.extra_state_attributes == {
        "tier_upper_bound": 800.0,
        "tier_usage_known": True,
        "cycle_usage": 300.0,
        "kwh_to_next_tier": 500.0,
    }
    # Usage unknown, or an unbounded top tier: no headroom figure.
    with patch.object(
        sensor, "_current", return_value=quote({"tier": "Over 800 kWh", "tier_upper_bound": None, "tier_usage_known": False})
    ):
        sensor._refresh_rate()
    assert sensor.native_value == "Over 800 kWh"
    assert "kwh_to_next_tier" not in sensor.extra_state_attributes
    # Over the ceiling never goes negative.
    with patch.object(sensor, "_current", return_value=quote({"tier": "x", "tier_upper_bound": 800.0, "cycle_usage": 900.0})):
        sensor._refresh_rate()
    assert sensor.extra_state_attributes["kwh_to_next_tier"] == 0.0
    # A flat plan has no tier, and no quote means unknown.
    with patch.object(sensor, "_current", return_value=quote({"plan": "Flat"})):
        sensor._refresh_rate()
    assert sensor.native_value is None
    assert sensor.extra_state_attributes is None
    with patch.object(sensor, "_current", return_value=None):
        sensor._refresh_rate()
    assert sensor.native_value is None


async def test_cycle_kwh_nets_register_statistics(hass: HomeAssistant) -> None:
    """Net-metered accounts have no merged statistic: add the registers (export is negative)."""
    from datetime import date
    from unittest.mock import patch

    from custom_components.dominionsc.coordinator import DominionSCCoordinator, list_statistic_ids

    entry = MockConfigEntry(domain=DOMAIN, data={"username": "u", "password": "p"}, options={})
    entry.add_to_hass(hass)
    with (
        patch("custom_components.dominionsc.coordinator.create_cookie_jar", return_value=MagicMock()),
        patch("custom_components.dominionsc.coordinator.async_create_clientsession", return_value=MagicMock()),
    ):
        coord = DominionSCCoordinator(hass, entry)

    changes = {
        "dominionsc:123_electric_111_energy_consumption": 5000.0,
        "dominionsc:123_electric_222_energy_consumption": -1500.0,
        # Another fuel and a cost series must not be counted.
        "dominionsc:123_gas_333_energy_consumption": 900.0,
        "dominionsc:123_electric_111_energy_cost": 7.0,
    }

    async def run(func, *args):
        if func is list_statistic_ids:
            return [{"statistic_id": statistic_id} for statistic_id in changes]
        (statistic_id,) = args[3]
        return {statistic_id: [{"change": changes[statistic_id]}]} if statistic_id in changes else {}

    instance = MagicMock()
    instance.async_add_executor_job = run
    with patch("custom_components.dominionsc.coordinator.get_instance", return_value=instance):
        forecast = MagicMock(start_date=date(2026, 7, 1))
        assert await coord._async_electric_cycle_kwh("123", ["ELECTRIC"], forecast) == pytest.approx(3.5)
