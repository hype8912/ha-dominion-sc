"""Net billing for solar accounts: the pure calculation and the coordinator pass that stores it."""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from dominionsc import RATE_5, BillingCycle
from homeassistant.core import HomeAssistant

from custom_components.dominionsc.const import (
    CONF_COST_MODE,
    CONF_EXTENDED_BACKFILL,
    CONF_EXTENDED_COST_BACKFILL,
    COST_MODE_RATE_5,
    COST_MODE_RATE_8,
)
from custom_components.dominionsc.coordinator import DominionSCCoordinator
from custom_components.dominionsc.net_billing import SURPLUS_CREDIT_PER_KWH, net_billing_costs

TZ = ZoneInfo("America/New_York")
ADDRESS = "123"
IMPORT_ID = "dominionsc:123_electric_111_energy_consumption"
EXPORT_ID = "dominionsc:123_electric_222_energy_consumption"


def _at(day: date, hour: int = 10) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=TZ)


def _fixed_per_hour(days: int) -> float:
    """Rate 5 basic charge and $1 monthly charge for one hour of a cycle."""
    return 0.42740 / 24 + 1.0 / (days * 24)


def _energy(costs: list[tuple[datetime, float]], days: int) -> list[float]:
    return [cost - _fixed_per_hour(days) for _, cost in costs]


def test_export_nets_against_import_in_the_same_period() -> None:
    day = date(2026, 8, 3)
    cycle = BillingCycle(date(2026, 8, 1), date(2026, 8, 30))
    costs = net_billing_costs([(_at(day, 10), 10.0), (_at(day, 11), -4.0)], RATE_5, [cycle])
    assert _energy(costs, 30) == pytest.approx([10 * 0.15074, -4 * 0.15074])


def test_surplus_is_credited_from_july_2026() -> None:
    cycle = BillingCycle(date(2026, 8, 1), date(2026, 8, 30))
    following = BillingCycle(date(2026, 8, 31), date(2026, 9, 29))
    hours = [(_at(date(2026, 8, 3)), -5.0), (_at(date(2026, 9, 2)), 2.0)]
    first, second = net_billing_costs(hours, RATE_5, [cycle, following])
    assert first[1] - _fixed_per_hour(30) == pytest.approx(-5 * SURPLUS_CREDIT_PER_KWH)
    # Nothing carried over: the next cycle's import is paid in full.
    assert second[1] - _fixed_per_hour(30) == pytest.approx(2 * 0.15074)


def test_surplus_carries_over_before_july_2026() -> None:
    cycle = BillingCycle(date(2026, 3, 1), date(2026, 3, 30))
    following = BillingCycle(date(2026, 3, 31), date(2026, 4, 29))
    hours = [(_at(date(2026, 3, 3)), -5.0), (_at(date(2026, 4, 2)), 8.0)]
    first, second = net_billing_costs(hours, RATE_5, [cycle, following])
    assert first[1] - _fixed_per_hour(30) == pytest.approx(0.0)
    assert second[1] - _fixed_per_hour(30) == pytest.approx(3 * 0.13701)


def test_hours_without_a_cycle_or_tariff_are_left_out() -> None:
    cycle = BillingCycle(date(2020, 1, 1), date(2020, 1, 30))
    hours = [(_at(date(2020, 1, 2)), 1.0), (_at(date(2026, 8, 3)), 1.0)]
    assert net_billing_costs(hours, RATE_5, [cycle]) == []


@pytest.fixture
def coord(hass: HomeAssistant, coordinator: DominionSCCoordinator) -> DominionSCCoordinator:
    coordinator.api.get_timezone.return_value = "America/New_York"
    coordinator._async_register_ids = AsyncMock(return_value=[IMPORT_ID, EXPORT_ID])
    coordinator._async_statistic_names = AsyncMock(return_value={})
    coordinator._push_cost_statistics = MagicMock()
    return coordinator


def _row(day: date, hour: int, **values: float) -> dict:
    return {"start": _at(day, hour).timestamp(), **values}


async def _apply(coord, consumption: dict, stored: list, options: dict, accounts=("ELECTRIC",), **kwargs):
    async def rows(ids, start, end, field):
        if field == "state":
            return consumption
        return {next(iter(ids)): stored} if stored else {}

    coord._async_rows = rows
    instance = MagicMock(async_block_till_done=AsyncMock())
    today = date.today()
    forecast = MagicMock(spec=["start_date", "end_date"])
    forecast.start_date, forecast.end_date = today - timedelta(days=10), today + timedelta(days=20)
    cycles = (BillingCycle(date(2026, 8, 1), date(2026, 8, 30)),)
    with (
        patch("custom_components.dominionsc.coordinator.get_instance", return_value=instance),
        patch("custom_components.dominionsc.coordinator.estimate_billing_cycles", return_value=cycles),
    ):
        await coord._async_apply_net_billing(ADDRESS, list(accounts), forecast, options, **kwargs)
    return coord._push_cost_statistics


DAY = date(2026, 8, 3)
SOLAR = {
    IMPORT_ID: [_row(DAY, 10, state=10000.0), _row(DAY, 11, state=1000.0)],
    EXPORT_ID: [_row(DAY, 10, state=-4000.0), _row(DAY, 11, state=None)],
}
EXTENDED = {CONF_COST_MODE: COST_MODE_RATE_5, CONF_EXTENDED_BACKFILL: True, CONF_EXTENDED_COST_BACKFILL: True}
HOUR_1 = 6 * 0.15074 + _fixed_per_hour(30)
HOUR_2 = 1 * 0.15074 + _fixed_per_hour(30)


async def test_net_cost_is_written_to_the_import_register(coord) -> None:
    push = await _apply(coord, SOLAR, [], EXTENDED)
    cost_id, _, statistics, _, total = push.call_args[0]
    assert cost_id == "dominionsc:123_electric_111_energy_cost"
    assert [row["state"] for row in statistics] == pytest.approx([HOUR_1, HOUR_2])
    assert total == pytest.approx(HOUR_1 + HOUR_2)


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        ({"dominionsc:123_electric_111_energy_cost": "Electric cost 123 (meter 111)"}, "Electric cost 123 (meter 111)"),
        ({IMPORT_ID: "Electric consumption 123 (meter 111)"}, "Electric cost 123 (meter 111)"),
        ({}, "Electric cost 123"),
    ],
)
async def test_net_cost_keeps_the_register_name(coord, names, expected) -> None:
    """Metadata is rewritten with the rows, so the register's own name must be kept."""
    coord._async_statistic_names.return_value = names
    push = await _apply(coord, SOLAR, [], EXTENDED)
    assert push.call_args[0][1] == expected


async def test_only_rows_from_the_first_difference_are_rewritten(coord) -> None:
    stored = [_row(DAY, 10, sum=HOUR_1), _row(DAY, 11, sum=99.0)]
    push = await _apply(coord, SOLAR, stored, {CONF_COST_MODE: COST_MODE_RATE_5})
    assert [row["sum"] for row in push.call_args[0][2]] == pytest.approx([HOUR_1 + HOUR_2])


async def test_matching_cost_is_not_rewritten(coord) -> None:
    stored = [_row(DAY, 10, sum=HOUR_1), _row(DAY, 11, sum=HOUR_1 + HOUR_2)]
    push = await _apply(coord, SOLAR, stored, {CONF_COST_MODE: COST_MODE_RATE_5})
    push.assert_not_called()


async def test_rewrite_from_a_date_continues_the_earlier_sum(coord) -> None:
    stored = [_row(DAY - timedelta(days=1), 10, sum=50.0)]
    push = await _apply(coord, SOLAR, stored, {CONF_COST_MODE: COST_MODE_RATE_5}, since=DAY)
    assert push.call_args[0][4] == pytest.approx(50.0 + HOUR_1 + HOUR_2)


async def test_without_extended_cost_a_new_series_starts_at_the_current_cycle(coord) -> None:
    push = await _apply(coord, SOLAR, [], {CONF_COST_MODE: COST_MODE_RATE_5})
    # The stored hours are older than the current cycle.
    push.assert_not_called()


@pytest.mark.parametrize(
    ("consumption", "options", "accounts"),
    [
        (SOLAR, {CONF_COST_MODE: COST_MODE_RATE_8}, ("ELECTRIC",)),  # not time-of-use
        (SOLAR, EXTENDED, ("GAS",)),
        ({IMPORT_ID: SOLAR[IMPORT_ID]}, EXTENDED, ("ELECTRIC",)),  # no export
    ],
)
async def test_net_billing_does_not_apply(coord, consumption, options, accounts) -> None:
    push = await _apply(coord, consumption, [], options, accounts)
    push.assert_not_called()


async def test_rows_are_read_from_the_recorder(coordinator: DominionSCCoordinator) -> None:
    instance = MagicMock(async_add_executor_job=AsyncMock(return_value={"id": []}))
    with patch("custom_components.dominionsc.coordinator.get_instance", return_value=instance):
        assert await coordinator._async_rows({"id"}, _at(DAY), None, "state") == {"id": []}


async def test_recalculation_also_applies_net_billing(coordinator: DominionSCCoordinator) -> None:
    coordinator.api.get_timezone.return_value = "America/New_York"
    coordinator.api.async_get_accounts = AsyncMock(return_value=(["ELECTRIC"], ADDRESS))
    coordinator.api.async_get_forecast = AsyncMock()
    coordinator._recalculate_one_account = AsyncMock()
    coordinator._async_apply_net_billing = AsyncMock()
    with patch("custom_components.dominionsc.coordinator.estimate_billing_cycles", return_value=()):
        await coordinator._async_recalculate_historic_costs_locked(DAY, DAY, {CONF_COST_MODE: COST_MODE_RATE_5})
    assert coordinator._async_apply_net_billing.await_args.kwargs == {"since": DAY}
