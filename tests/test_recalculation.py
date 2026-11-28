"""
Unit tests for historic cost recalculation.

Covers `_async_recalculate_historic_costs_locked` and
`_recalculate_one_account`: which accounts get re-priced, how the running
cost sum is seeded and carried forward, and how API failures surface.
Split out of test_coordinator.py.
"""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from dominionsc.exceptions import ApiException
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.dominionsc.const import (
    CONF_COST_MODE,
    CONF_FIXED_RATE,
    COST_MODE_FIXED,
    COST_MODE_NONE,
    COST_MODE_RATE_8,
    DOMAIN,
)
from custom_components.dominionsc.coordinator import (
    DominionSCCoordinator,
)

from ._builders import make_forecast

# ---------------------------------------------------------------------------
# 10. Historic cost recalculation
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_cycle_usage_query():
    """Skip the recorder read behind the current-rate tier lookup (tested separately)."""
    with (
        patch.object(DominionSCCoordinator, "_async_electric_cycle_kwh", new=AsyncMock(return_value=None)),
        patch.object(DominionSCCoordinator, "_async_gas_cycle_usage", new=AsyncMock(return_value=None)),
    ):
        yield


async def test_recalculate_none_mode_skips(coordinator: DominionSCCoordinator) -> None:
    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    with patch.object(coordinator, "_recalculate_one_account", new=AsyncMock()) as one:
        await coordinator._async_recalculate_historic_costs_locked(start, end, {CONF_COST_MODE: COST_MODE_NONE})
    one.assert_not_awaited()


async def test_recalculate_no_electric_account_skips(
    coordinator: DominionSCCoordinator,
) -> None:
    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"GAS"}, "address"))
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    with patch.object(coordinator, "_recalculate_one_account", new=AsyncMock()) as one:
        await coordinator._async_recalculate_historic_costs_locked(
            start, end, {CONF_COST_MODE: COST_MODE_FIXED, CONF_FIXED_RATE: 0.2}
        )
    one.assert_not_awaited()


async def test_recalculate_no_consumption_rows_warns(
    coordinator: DominionSCCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC"}, "address"))
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value={})
    with (
        patch("custom_components.dominionsc.coordinator.get_instance", return_value=recorder),
        patch("custom_components.dominionsc.coordinator.async_add_external_statistics") as push,
        caplog.at_level(logging.WARNING, logger="custom_components.dominionsc.coordinator"),
    ):
        await coordinator._async_recalculate_historic_costs_locked(
            start, end, {CONF_COST_MODE: COST_MODE_FIXED, CONF_FIXED_RATE: 0.2}
        )
    assert "No ELECTRIC consumption data" in caplog.text
    push.assert_not_called()


async def test_recalculate_fixed_success(coordinator: DominionSCCoordinator) -> None:
    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC"}, "123 Main"))
    cid = "dominionsc:123_main_electric_energy_consumption"
    rows = {
        cid: [
            {
                "start": datetime.combine(start, datetime.min.time()).timestamp(),
                "state": 1000.0,
            }
        ]
    }
    recorder = MagicMock()

    async def executor(func, *_args):
        if func.__name__ == "statistics_during_period":
            return rows
        return {}

    recorder.async_add_executor_job = executor
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coordinator, "_push_cost_statistics") as push,
    ):
        await coordinator._async_recalculate_historic_costs_locked(
            start, end, {CONF_COST_MODE: COST_MODE_FIXED, CONF_FIXED_RATE: 0.2}
        )
    push.assert_called_once()


async def test_recalculate_seeds_previous_cost(
    coordinator: DominionSCCoordinator,
) -> None:
    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC"}, "123 Main"))
    cid = "dominionsc:123_main_electric_energy_consumption"
    cost_id = "dominionsc:123_main_electric_energy_cost"
    row_start = datetime.combine(start, datetime.min.time()).timestamp()
    prior_start = datetime.combine(
        start - timedelta(days=1),
        datetime.min.time(),
        tzinfo=__import__("datetime").timezone.utc,
    ).timestamp()
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(
        side_effect=[
            {cid: [{"start": row_start, "state": 1000}]},
            {cost_id: [{"start": prior_start, "sum": 5.0}]},
        ]
    )
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coordinator, "_push_cost_statistics") as push,
    ):
        await coordinator._async_recalculate_historic_costs_locked(
            start, end, {CONF_COST_MODE: COST_MODE_FIXED, CONF_FIXED_RATE: 0.2}
        )
    assert push.call_args.args[-1] == 5.2


async def test_recalculate_ignores_prior_cost_after_window(
    coordinator: DominionSCCoordinator,
) -> None:
    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC"}, "123 Main"))
    cid = "dominionsc:123_main_electric_energy_consumption"
    cost_id = "dominionsc:123_main_electric_energy_cost"
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(
        side_effect=[
            {
                cid: [
                    {
                        "start": datetime.combine(start, datetime.min.time()).timestamp(),
                        "state": 1000,
                    }
                ]
            },
            # The recorder is asked only for cost rows *before* window_start, so a
            # row dated inside the window is never returned -- hence no seed.
            {cost_id: []},
        ]
    )
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coordinator, "_push_cost_statistics") as push,
    ):
        await coordinator._async_recalculate_historic_costs_locked(
            start, end, {CONF_COST_MODE: COST_MODE_FIXED, CONF_FIXED_RATE: 0.2}
        )
    assert push.call_args.args[-1] == 0.2

    # The guard now lives in the query bound rather than a post-hoc timestamp
    # check, so assert the bound itself: the cost lookup must end at the window
    # start. Seeding from the newest row regardless of date restarted the
    # cumulative sum mid-series (see _recalculate_one_account).
    cost_query = recorder.async_add_executor_job.call_args_list[1].args
    window_start = datetime.combine(start, datetime.min.time(), tzinfo=UTC)
    assert cost_query[3] == window_start, "cost seed lookup must be bounded by window_start"
    assert cost_query[4] == {cost_id}


async def test_recalculate_tiered_and_seeded(
    coordinator: DominionSCCoordinator,
) -> None:
    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    anchor = date.today() - timedelta(days=20)
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC"}, "123 Main"))
    coordinator.api.async_get_forecast = AsyncMock(return_value=make_forecast(anchor, anchor + timedelta(days=10)))
    cid = "dominionsc:123_main_electric_energy_consumption"
    before = datetime.combine(start - timedelta(days=1), datetime.min.time()).timestamp()
    inside = datetime.combine(start, datetime.min.time()).timestamp()
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(
        side_effect=[
            {cid: [{"start": before, "state": 100}, {"start": inside, "state": 100}]},
            {"cost": [{"start": before, "sum": 3}]},
        ]
    )
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch(
            "custom_components.dominionsc.coordinator.IntervalCostCalculator.price",
            return_value=1.0,
        ) as calc,
        patch("custom_components.dominionsc.coordinator.IntervalCostCalculator.observe") as observe,
        patch.object(coordinator, "_push_cost_statistics") as push,
    ):
        await coordinator._async_recalculate_historic_costs_locked(start, end, {CONF_COST_MODE: COST_MODE_RATE_8})
    # The row before the window only seeds cycle-to-date usage; the one inside is priced.
    assert observe.call_count == 1
    assert calc.call_count == 1
    assert push.called


async def test_recalculate_no_cost_rows_does_not_push(
    coordinator: DominionSCCoordinator,
) -> None:
    """Zero-state rows produce no cost entries → _push_cost_statistics not called."""
    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    coordinator.api.get_timezone = MagicMock(return_value=None)
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC"}, "123 Main"))
    cid = "dominionsc:123_main_electric_energy_consumption"
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(
        side_effect=[
            {
                cid: [
                    {
                        "start": datetime.combine(start, datetime.min.time()).timestamp(),
                        "state": 0,
                    }
                ]
            },
            {
                "dominionsc:123_main_electric_energy_cost": [
                    {
                        "start": datetime.combine(start - timedelta(days=1), datetime.min.time()),
                        "sum": None,
                    }
                ]
            },
        ]
    )
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch(
            "custom_components.dominionsc.coordinator.dt_util.async_get_time_zone",
            new=AsyncMock(return_value=None),
        ),
        patch.object(coordinator, "_push_cost_statistics") as push,
    ):
        await coordinator._async_recalculate_historic_costs_locked(
            start, end, {CONF_COST_MODE: COST_MODE_FIXED, CONF_FIXED_RATE: 0.2}
        )
    push.assert_not_called()


async def test_recalculate_gas_no_gas_account_skips(
    coordinator: DominionSCCoordinator,
) -> None:
    """Gas cost mode set but no GAS account present -> nothing to recalculate."""
    from custom_components.dominionsc.const import (
        CONF_GAS_COST_MODE,
        COST_MODE_RATE_32S,
    )

    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC"}, "123 Main"))
    with patch.object(coordinator, "_recalculate_one_account", new=AsyncMock()) as one:
        await coordinator._async_recalculate_historic_costs_locked(
            start,
            end,
            {CONF_COST_MODE: COST_MODE_NONE, CONF_GAS_COST_MODE: COST_MODE_RATE_32S},
        )
    one.assert_not_awaited()


async def test_recalculate_gas_success(coordinator: DominionSCCoordinator) -> None:
    """Enabling a gas rate plan prices previously-recorded gas consumption.

    Regression test for the bug where gas consumption recorded before (or
    without) a priced cost mode stayed at $0.00 forever -- recalculation
    used to only handle ELECTRIC.
    """
    from custom_components.dominionsc.const import (
        CONF_GAS_COST_MODE,
        COST_MODE_RATE_32S,
    )

    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"GAS"}, "123 Main"))
    cid = "dominionsc:123_main_gas_energy_consumption"
    rows = {
        cid: [
            {
                # 1000 ft³ -> 10.36 therms (1.036 therms/CCF) -> 10.36 * $2.04149 at Rate 32S.
                "start": datetime.combine(start, datetime.min.time()).timestamp(),
                "state": 1000.0,
            }
        ]
    }
    recorder = MagicMock()

    async def executor(func, *_args):
        if func.__name__ == "statistics_during_period":
            return rows
        return {}

    recorder.async_add_executor_job = executor
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coordinator, "_push_cost_statistics") as push,
    ):
        await coordinator._async_recalculate_historic_costs_locked(
            start,
            end,
            {CONF_COST_MODE: COST_MODE_NONE, CONF_GAS_COST_MODE: COST_MODE_RATE_32S},
        )
    push.assert_called_once()
    assert push.call_args.args[0] == "dominionsc:123_main_gas_energy_cost"
    assert push.call_args.args[-1] == pytest.approx(10.36 * 2.04149)


async def test_recalculate_electric_and_gas_both_run(
    coordinator: DominionSCCoordinator,
) -> None:
    """When both cost modes change, both accounts get recalculated independently."""
    from custom_components.dominionsc.const import (
        CONF_GAS_COST_MODE,
        COST_MODE_RATE_32S,
    )

    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC", "GAS"}, "123 Main"))
    electric_cid = "dominionsc:123_main_electric_energy_consumption"
    gas_cid = "dominionsc:123_main_gas_energy_consumption"
    row_start = datetime.combine(start, datetime.min.time()).timestamp()

    async def executor(func, *args):
        if func.__name__ == "statistics_during_period":
            stat_ids = args[3]
            if electric_cid in stat_ids:
                return {electric_cid: [{"start": row_start, "state": 1000.0}]}
            if gas_cid in stat_ids:
                return {gas_cid: [{"start": row_start, "state": 1000.0}]}
        return {}

    recorder = MagicMock()
    recorder.async_add_executor_job = executor
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coordinator, "_push_cost_statistics") as push,
    ):
        await coordinator._async_recalculate_historic_costs_locked(
            start,
            end,
            {
                CONF_COST_MODE: COST_MODE_FIXED,
                CONF_FIXED_RATE: 0.2,
                CONF_GAS_COST_MODE: COST_MODE_RATE_32S,
            },
        )
    assert push.call_count == 2
    pushed_ids = {call.args[0] for call in push.call_args_list}
    assert pushed_ids == {
        "dominionsc:123_main_electric_energy_cost",
        "dominionsc:123_main_gas_energy_cost",
    }


async def test_public_recalculation_lock(coordinator: DominionSCCoordinator) -> None:
    with patch.object(coordinator, "_async_recalculate_historic_costs_locked", new=AsyncMock()) as locked:
        await coordinator.async_recalculate_historic_costs(
            date.today() - timedelta(days=1),
            date.today(),
            {CONF_COST_MODE: COST_MODE_NONE},
        )
    locked.assert_awaited_once()


async def test_recalculation_network_error_is_caught(
    coordinator: DominionSCCoordinator,
) -> None:
    """A network failure during recalculation is caught and surfaced as a
    notification instead of leaking as an unhandled task exception -- this
    coroutine runs fire-and-forget via hass.async_create_task in the options
    flow, so nothing else will ever observe an exception raised here."""
    with (
        patch.object(
            coordinator,
            "_async_recalculate_historic_costs_locked",
            new=AsyncMock(side_effect=TimeoutError("boom")),
        ),
        patch("custom_components.dominionsc.coordinator.persistent_notification.async_create") as notify,
    ):
        await coordinator.async_recalculate_historic_costs(
            date.today() - timedelta(days=1),
            date.today(),
            {CONF_COST_MODE: COST_MODE_NONE},
        )
    notify.assert_called_once()
    assert not coordinator.recalculation_lock.locked()


async def test_async_update_data_gas_cost_populated(
    hass: HomeAssistant,
) -> None:
    """gas_cost_to_date is populated from statistics when GAS has a cost mode."""
    from custom_components.dominionsc.const import (
        CONF_GAS_COST_MODE,
        COST_MODE_RATE_32S,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: "user", CONF_PASSWORD: "password"},
        options={
            CONF_COST_MODE: COST_MODE_RATE_8,
            CONF_GAS_COST_MODE: COST_MODE_RATE_32S,
        },
    )
    entry.add_to_hass(hass)
    coord = DominionSCCoordinator(hass, entry)
    coord.api = MagicMock()
    coord.api.async_login = AsyncMock()
    coord.api.async_get_accounts = AsyncMock(return_value=(["ELECTRIC", "GAS"], "addr"))
    coord.api.async_get_forecast = AsyncMock(return_value=None)

    gas_cost_stat_id = "dominionsc:addr_gas_energy_cost"
    mock_gas_stat = {gas_cost_stat_id: [{"sum": 45.67}]}

    def fake_get_last_statistics(hass_inner, n, stat_id, convert, fields):
        if stat_id == gas_cost_stat_id:
            return mock_gas_stat
        return {}

    with (
        patch.object(
            coord,
            "_insert_statistics",
            new=AsyncMock(
                return_value={
                    "ELECTRIC": datetime(2025, 7, 1),
                    "GAS": datetime(2025, 7, 1),
                }
            ),
        ),
        patch("custom_components.dominionsc.coordinator.get_instance") as mock_get_instance,
    ):
        mock_get_instance.return_value.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))
        with patch(
            "custom_components.dominionsc.coordinator.get_last_statistics",
            side_effect=fake_get_last_statistics,
        ):
            result = await coord._async_update_data()

    assert result.gas_cost_to_date == 45.67


async def test_async_update_data_gas_cost_empty_stats(
    hass: HomeAssistant,
) -> None:
    """gas_cost_to_date is None when get_last_statistics returns empty."""
    from custom_components.dominionsc.const import (
        CONF_GAS_COST_MODE,
        COST_MODE_RATE_32S,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: "user", CONF_PASSWORD: "password"},
        options={
            CONF_COST_MODE: COST_MODE_RATE_8,
            CONF_GAS_COST_MODE: COST_MODE_RATE_32S,
        },
    )
    entry.add_to_hass(hass)
    coord = DominionSCCoordinator(hass, entry)
    coord.api = MagicMock()
    coord.api.async_login = AsyncMock()
    coord.api.async_get_accounts = AsyncMock(return_value=(["ELECTRIC", "GAS"], "addr"))
    coord.api.async_get_forecast = AsyncMock(return_value=None)

    with (
        patch.object(
            coord,
            "_insert_statistics",
            new=AsyncMock(return_value={"ELECTRIC": datetime(2025, 7, 1)}),
        ),
        patch("custom_components.dominionsc.coordinator.get_instance") as mock_get_instance,
    ):
        mock_get_instance.return_value.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))
        with patch(
            "custom_components.dominionsc.coordinator.get_last_statistics",
            return_value={},
        ):
            result = await coord._async_update_data()

    assert result.gas_cost_to_date is None


async def test_async_update_data_gas_cost_mode_none(
    hass: HomeAssistant,
) -> None:
    """gas_cost_to_date is None when gas cost mode is COST_MODE_NONE."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: "user", CONF_PASSWORD: "password"},
        options={CONF_COST_MODE: COST_MODE_RATE_8},
    )
    entry.add_to_hass(hass)
    coord = DominionSCCoordinator(hass, entry)
    coord.api = MagicMock()
    coord.api.async_login = AsyncMock()
    coord.api.async_get_accounts = AsyncMock(return_value=(["ELECTRIC", "GAS"], "addr"))
    coord.api.async_get_forecast = AsyncMock(return_value=None)

    with patch.object(
        coord,
        "_insert_statistics",
        new=AsyncMock(return_value={"ELECTRIC": datetime(2025, 7, 1)}),
    ):
        result = await coord._async_update_data()

    assert result.gas_cost_to_date is None


async def test_async_update_data_uses_stored_service_addr_for_stat_ids(
    hass: HomeAssistant,
) -> None:
    """When CONF_SERVICE_ADDR is stored in entry.data, _insert_statistics uses it instead of the live API value."""
    from custom_components.dominionsc.const import CONF_SERVICE_ADDR

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "user",
            CONF_PASSWORD: "password",
            CONF_SERVICE_ADDR: "stored_addr",
        },
        options={CONF_COST_MODE: COST_MODE_RATE_8},
    )
    entry.add_to_hass(hass)
    coord = DominionSCCoordinator(hass, entry)
    coord.api = MagicMock()
    coord.api.async_login = AsyncMock()
    # Live API returns a different address than what is stored
    coord.api.async_get_accounts = AsyncMock(return_value=(["ELECTRIC", "GAS"], "live_addr"))
    coord.api.async_get_forecast = AsyncMock(return_value=None)

    captured_addr: list[str] = []

    async def capturing_insert_statistics(accounts, service_addr, forecast):
        captured_addr.append(service_addr)
        return {}

    with patch.object(coord, "_insert_statistics", side_effect=capturing_insert_statistics):
        await coord._async_update_data()

    assert captured_addr == ["stored_addr"], f"Expected _insert_statistics to be called with 'stored_addr', got {captured_addr}"


async def test_recalculate_resums_rows_after_requested_end(
    coordinator: DominionSCCoordinator,
) -> None:
    """Rows after the requested end date are re-summed, not left on a stale baseline.

    ``sum`` is cumulative across the whole series, so stopping at the requested
    end date would leave every later row carrying a sum computed from the old
    prices — a step discontinuity that makes HA's period-over-period cost math
    (which works on sum deltas) wrong from that point on.
    """
    start, end = date.today() - timedelta(days=3), date.today() - timedelta(days=2)
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC"}, "123 Main"))
    cid = "dominionsc:123_main_electric_energy_consumption"
    cost_id = "dominionsc:123_main_electric_energy_cost"

    # Three hourly rows: one inside the window, two *after* the requested end.
    hours = [
        datetime.combine(start, datetime.min.time(), tzinfo=UTC),
        datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=UTC),
        datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=UTC) + timedelta(hours=1),
    ]
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(
        side_effect=[
            {cid: [{"start": h.timestamp(), "state": 1000} for h in hours]},
            {cost_id: [{"start": (hours[0] - timedelta(hours=1)).timestamp(), "sum": 10.0}]},
        ]
    )

    with (
        patch("custom_components.dominionsc.coordinator.get_instance", return_value=recorder),
        patch.object(coordinator, "_push_cost_statistics") as push,
    ):
        await coordinator._async_recalculate_historic_costs_locked(
            start, end, {CONF_COST_MODE: COST_MODE_FIXED, CONF_FIXED_RATE: 0.2}
        )

    rows = push.call_args.args[2]
    # Every row is emitted, including the two past the requested end date.
    assert len(rows) == len(hours)
    # Seeded from the prior row (10.0) and accumulating 0.2 per row, continuously.
    assert [r["sum"] for r in rows] == pytest.approx([10.2, 10.4, 10.6])
    assert push.call_args.args[-1] == pytest.approx(10.6)


async def test_recalculate_reuses_cached_forecast(
    coordinator: DominionSCCoordinator,
) -> None:
    """A tiered recalculation uses the coordinator's forecast instead of re-fetching.

    Re-fetching made recalculation fail outright when the forecast endpoint
    returned HTML instead of JSON, even though every input it needs was already
    in hand.
    """
    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC"}, "123 Main"))
    coordinator.api.async_get_forecast = AsyncMock(side_effect=AssertionError("must not re-fetch"))
    coordinator.data = MagicMock()
    coordinator.data.forecast = make_forecast(start - timedelta(days=30), end)

    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(side_effect=[{}, {}])
    with (
        patch("custom_components.dominionsc.coordinator.get_instance", return_value=recorder),
        patch.object(coordinator, "_push_cost_statistics"),
    ):
        await coordinator._async_recalculate_historic_costs_locked(start, end, {CONF_COST_MODE: COST_MODE_RATE_8})

    coordinator.api.async_get_forecast.assert_not_awaited()


async def test_recalculate_falls_back_to_fetching_forecast(
    coordinator: DominionSCCoordinator,
) -> None:
    """With no cached forecast (e.g. first poll failed), it still fetches one."""
    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC"}, "123 Main"))
    coordinator.api.async_get_forecast = AsyncMock(return_value=make_forecast(start - timedelta(days=30), end))
    coordinator.data = MagicMock()
    coordinator.data.forecast = None

    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(side_effect=[{}, {}])
    with (
        patch("custom_components.dominionsc.coordinator.get_instance", return_value=recorder),
        patch.object(coordinator, "_push_cost_statistics"),
    ):
        await coordinator._async_recalculate_historic_costs_locked(start, end, {CONF_COST_MODE: COST_MODE_RATE_8})

    coordinator.api.async_get_forecast.assert_awaited_once()


async def test_recalculate_failure_logs_response_shape(
    coordinator: DominionSCCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An ApiException's unparseable body is surfaced, not swallowed.

    "Failed to decode forecast data" alone cannot distinguish an API change from
    an HTML error page, which is exactly what the endpoint returns on a stale
    session.
    """
    import logging

    start, end = date.today() - timedelta(days=2), date.today() - timedelta(days=1)
    err = ApiException("Failed to decode forecast data.", url="https://example/x", response_text="<html>login</html>")

    with (
        patch.object(coordinator, "_async_recalculate_historic_costs_locked", side_effect=err),
        patch("custom_components.dominionsc.coordinator.persistent_notification.async_create"),
        caplog.at_level(logging.DEBUG, logger="custom_components.dominionsc.coordinator"),
    ):
        await coordinator.async_recalculate_historic_costs(start, end, {CONF_COST_MODE: COST_MODE_RATE_8})

    assert "Unexpected response" in caplog.text
    assert "<html>" in caplog.text
