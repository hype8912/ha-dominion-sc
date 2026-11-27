"""
Unit tests for the DominionSC coordinator and its pure-function helpers.

The pure helpers (_build_statistic_ids, _resolve_cost_config, etc.) now live in
their own modules but are re-exported from coordinator for backward compat; tests
import them via the coordinator re-export so this file tests both paths.

Organization:
  1. Pure helpers: statistic-ID construction and cost-config resolution
  2. Pure helpers: billing-cycle gap, estimation and lookup
  3. Coordinator lifecycle: initialization and _async_update_data
  4. Statistics pipeline: _insert_statistics
  5. Statistics pipeline: _backfill_statistics and _update_statistics
  6. Statistics pipeline: _aggregate_hourly_data
  7. Statistics pipeline: _process_and_insert_statistics and _push_cost_statistics

Split out of this module when it passed 2,600 lines:
  - ``test_cost.py``           cost calculation (tiered / TOU / flat, seasons)
  - ``test_recalculation.py``  historic cost recalculation
  - ``conftest.py``            the ``entry`` and ``coordinator`` fixtures
  - ``_builders.py``           ``make_forecast`` / ``metadata`` builders
"""

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from dominionsc import RATE_8
from dominionsc.exceptions import ApiException, CannotConnect, InvalidAuth, MfaChallenge
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.dominionsc.const import (
    CONF_COST_MODE,
    CONF_EXTENDED_BACKFILL,
    CONF_EXTENDED_COST_BACKFILL,
    CONF_FIXED_RATE,
    COST_MODE_FIXED,
    COST_MODE_NONE,
    COST_MODE_RATE_8,
    DOMAIN,
)
from custom_components.dominionsc.coordinator import (
    DominionSCCoordinator,
    DominionSCData,
    DominionSCStatisticMetadata,
    _billing_cycle_get_gap,
    _build_statistic_ids,
    _calculate_cost_for_wh,
    _estimate_billing_cycles,
    _find_billing_cycle_for_date,
    _resolve_cost_config,
)

from ._builders import make_forecast, metadata

# ---------------------------------------------------------------------------
# 1. Pure helpers: statistic-ID construction and cost-config resolution
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_cycle_usage_query():
    """Skip the recorder read behind the current-rate tier lookup (tested separately)."""
    with patch.object(DominionSCCoordinator, "_async_electric_cycle_kwh", new=AsyncMock(return_value=None)):
        yield


def test_build_statistic_ids_electric() -> None:
    cid, cost_id, prefix = _build_statistic_ids("123 Oak St", "ELECTRIC")
    assert cid == f"{DOMAIN}:123_oak_st_electric_energy_consumption"
    assert cost_id == f"{DOMAIN}:123_oak_st_electric_energy_cost"
    from string import Template

    assert isinstance(prefix, Template)
    assert "Electric" in prefix.template


def test_build_statistic_ids_gas() -> None:
    cid, cost_id, _prefix = _build_statistic_ids("456-789", "GAS")
    assert cid == f"{DOMAIN}:456_789_gas_energy_consumption"
    # Phase 4: gas accounts now have a cost_id (nullified by coordinator when no gas mode active)
    assert cost_id == f"{DOMAIN}:456_789_gas_energy_cost"


def test_resolve_cost_config_default() -> None:
    mode, _rate, plan = _resolve_cost_config({})
    assert mode == COST_MODE_RATE_8
    assert plan is RATE_8


def test_resolve_cost_config_fixed() -> None:
    mode, rate, sched = _resolve_cost_config({"cost_mode": COST_MODE_FIXED, "fixed_rate": 0.15})
    assert mode == COST_MODE_FIXED
    assert rate == 0.15
    assert sched is None


# ---------------------------------------------------------------------------
# 2. Pure helpers: billing-cycle gap, estimation and lookup
# ---------------------------------------------------------------------------


def test_billing_gap_january() -> None:
    assert _billing_cycle_get_gap(date(2025, 1, 1)) == 30


def test_billing_gap_february() -> None:
    assert _billing_cycle_get_gap(date(2025, 2, 1)) == 31


def test_billing_gap_april_leap_vs_non_leap() -> None:
    assert _billing_cycle_get_gap(date(2024, 4, 1)) == 31  # leap year
    assert _billing_cycle_get_gap(date(2025, 4, 1)) == 30  # non-leap year


def test_billing_gap_june_leap_vs_non_leap() -> None:
    assert _billing_cycle_get_gap(date(2024, 6, 1)) == 30  # leap year
    assert _billing_cycle_get_gap(date(2025, 6, 1)) == 31  # non-leap year


def test_billing_gap_fallback_branch() -> None:
    # month=13 exercises the fallback path (returns 30)
    assert _billing_cycle_get_gap(cast("date", SimpleNamespace(month=13, year=2025))) == 30


def test_estimate_billing_cycles_expansion() -> None:
    cycles = _estimate_billing_cycles(date(2025, 7, 1), date(2025, 7, 31), date(2025, 5, 1), date(2025, 9, 1))
    assert cycles[0][0] <= date(2025, 5, 1)
    assert cycles[-1][1] >= date(2025, 9, 1)


def test_estimate_billing_cycles_backward() -> None:
    cycles = _estimate_billing_cycles(date(2025, 7, 31), date(2025, 7, 31), date(2025, 7, 1))
    assert len(cycles) >= 1


def test_estimate_billing_cycles_forward() -> None:
    cycles = _estimate_billing_cycles(date(2025, 7, 1), date(2025, 7, 31), date(2025, 7, 1), latest=date(2025, 8, 15))
    assert any(end > date(2025, 7, 31) for _, end in cycles)


def test_estimate_billing_cycles_single_month() -> None:
    cycles = _estimate_billing_cycles(date(2025, 1, 1), date(2025, 1, 31), date(2025, 1, 15))
    assert len(cycles) == 1


def test_find_billing_cycle_hit() -> None:
    cycles = [(date(2025, 7, 1), date(2025, 7, 31))]
    assert _find_billing_cycle_for_date(date(2025, 7, 15), cycles) == (
        date(2025, 7, 1),
        date(2025, 7, 31),
    )


def test_find_billing_cycle_miss() -> None:
    cycles = _estimate_billing_cycles(date(2025, 7, 1), date(2025, 7, 31), date(2025, 5, 1), date(2025, 9, 1))
    assert _find_billing_cycle_for_date(date(2030, 1, 1), cycles) is None


# ---------------------------------------------------------------------------
# 3. Coordinator lifecycle: initialization and _async_update_data
# ---------------------------------------------------------------------------


async def test_coordinator_init(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.dominionsc.coordinator.create_cookie_jar",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.dominionsc.coordinator.async_create_clientsession",
            return_value=MagicMock(),
        ),
    ):
        coord = DominionSCCoordinator(hass, entry)
    assert coord.api is not None
    assert len(coord._listeners) > 0


def test_coordinator_init_with_extended_backfill_options(
    hass: HomeAssistant,
) -> None:
    """Coordinator registers listener even when extended backfill options are set."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: "u", CONF_PASSWORD: "p"},
        options={
            "extended_backfill": True,
            "extended_cost_backfill": False,
            CONF_COST_MODE: COST_MODE_FIXED,
        },
    )
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.dominionsc.coordinator.create_cookie_jar",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.dominionsc.coordinator.async_create_clientsession",
            return_value=MagicMock(),
        ),
    ):
        coord = DominionSCCoordinator(hass, entry)
    assert coord._listeners
    assert next(iter(coord._listeners)) is not None


async def test_async_update_data_happy_path(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    coord = DominionSCCoordinator(hass, entry)
    coord.api = MagicMock()
    coord.api.async_login = AsyncMock()
    coord.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC"}, "123 Main"))
    forecast_mock = MagicMock()
    forecast_mock.start_date = datetime(2025, 7, 23).date()
    forecast_mock.end_date = datetime(2025, 7, 31).date()
    coord.api.async_get_forecast = AsyncMock(return_value=forecast_mock)
    with patch.object(
        coord,
        "_insert_statistics",
        new=AsyncMock(return_value={"ELECTRIC": datetime(2025, 7, 1)}),
    ):
        data = await coord._async_update_data()
    assert isinstance(data, DominionSCData)
    assert "ELECTRIC" in data.accounts


async def test_async_update_data_multi_account_missing_last_changed(
    hass: HomeAssistant,
) -> None:
    """GAS account gets last_changed=None when _insert_statistics only returns ELECTRIC."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: "u", CONF_PASSWORD: "p"},
        options={CONF_COST_MODE: COST_MODE_RATE_8},
    )
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.dominionsc.coordinator.create_cookie_jar",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.dominionsc.coordinator.async_create_clientsession",
            return_value=MagicMock(),
        ),
    ):
        coord = DominionSCCoordinator(hass, entry)
    coord.api.async_login = AsyncMock()
    coord.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC", "GAS"}, "address"))
    forecast = make_forecast(date.today() - timedelta(days=2), date.today())
    coord.api.async_get_forecast = AsyncMock(return_value=forecast)
    changed = datetime.now()
    with patch.object(
        coord,
        "_insert_statistics",
        new=AsyncMock(return_value={"ELECTRIC": changed}),
    ):
        result = await coord._async_update_data()
    assert result.accounts["ELECTRIC"].last_changed == changed
    assert result.accounts["GAS"].last_changed is None


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (InvalidAuth("bad"), ConfigEntryAuthFailed),
        (MfaChallenge("mfa", MagicMock()), ConfigEntryAuthFailed),
        (CannotConnect("down"), UpdateFailed),
    ],
)
async def test_update_login_errors(coordinator: DominionSCCoordinator, exc: Exception, expected: type[Exception]) -> None:
    coordinator.api.async_login = AsyncMock(side_effect=exc)
    with pytest.raises(expected):
        await coordinator._async_update_data()


async def test_update_login_api_exception_reraises(
    coordinator: DominionSCCoordinator,
) -> None:
    coordinator.api.async_login = AsyncMock(side_effect=ApiException("err", "https://example.test"))
    with pytest.raises(ApiException):
        await coordinator._async_update_data()


async def test_update_api_errors(coordinator: DominionSCCoordinator) -> None:
    coordinator.api.async_login = AsyncMock()
    coordinator.api.async_get_accounts = AsyncMock(return_value=({"ELECTRIC"}, "address"))
    coordinator.api.async_get_forecast = AsyncMock(side_effect=CannotConnect("down"))
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    coordinator.api.async_get_forecast = AsyncMock(side_effect=ApiException("bad", "url"))
    with pytest.raises(ApiException):
        await coordinator._async_update_data()


# ---------------------------------------------------------------------------
# 4. Statistics pipeline: _insert_statistics
# ---------------------------------------------------------------------------


async def test_insert_existing_stat_runs_update(
    coordinator: DominionSCCoordinator,
) -> None:
    """When the recorder already has data, _update_statistics is called."""
    recorder = MagicMock()

    async def executor(_func, _hass, _count, statistic_id, *_args):
        return {statistic_id: [{"start": datetime.now(), "sum": 1}]}

    recorder.async_add_executor_job = executor
    forecast = make_forecast(date.today() - timedelta(days=3), date.today())
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coordinator, "_update_statistics", new=AsyncMock()) as update,
    ):
        result = await coordinator._insert_statistics(["ELECTRIC"], "address", forecast)
    assert result == {}
    update.assert_awaited_once()


async def test_insert_electric_with_cost_mode_none_nullifies_cost_id(
    hass: HomeAssistant,
) -> None:
    """ELECTRIC account with COST_MODE_NONE → cost_id nullified in _process_account."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: "u", CONF_PASSWORD: "p"},
        options={CONF_COST_MODE: COST_MODE_NONE},
    )
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.dominionsc.coordinator.create_cookie_jar",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.dominionsc.coordinator.async_create_clientsession",
            return_value=MagicMock(),
        ),
    ):
        coord = DominionSCCoordinator(hass, entry)
        coord.api = MagicMock()
        coord.api.get_timezone = MagicMock(return_value="UTC")

    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value={})
    forecast = make_forecast(date.today(), date.today())
    coord.api.async_get_register_reads = AsyncMock(return_value=[])
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coord, "_backfill_statistics", new=AsyncMock()) as m_back,
    ):
        await coord._insert_statistics(["ELECTRIC"], "123 Main", forecast)
    # _backfill_statistics called with metadata that has cost_id=None (COST_MODE_NONE)
    m_back.assert_awaited_once()
    call_meta = m_back.call_args[0][0]
    assert call_meta.cost_id is None


async def test_insert_gas_with_gas_cost_mode_preserves_cost_id(
    hass: HomeAssistant,
) -> None:
    """GAS account with gas cost mode configured → cost_id preserved in _process_account."""
    from custom_components.dominionsc.const import (
        CONF_GAS_COST_MODE,
        COST_MODE_RATE_32S,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: "u", CONF_PASSWORD: "p"},
        options={CONF_GAS_COST_MODE: COST_MODE_RATE_32S},
    )
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.dominionsc.coordinator.create_cookie_jar",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.dominionsc.coordinator.async_create_clientsession",
            return_value=MagicMock(),
        ),
    ):
        coord = DominionSCCoordinator(hass, entry)
        coord.api = MagicMock()
        coord.api.get_timezone = MagicMock(return_value="UTC")

    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value={})
    forecast = make_forecast(date.today(), date.today())
    coord.api.async_get_register_reads = AsyncMock(return_value=[])
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coord, "_backfill_statistics", new=AsyncMock()) as m_back,
    ):
        await coord._insert_statistics(["GAS"], "123 Main", forecast)
    # cost_id preserved (not nullified) because gas cost mode is active
    m_back.assert_awaited_once()
    call_meta = m_back.call_args[0][0]
    assert call_meta.cost_id is not None


async def test_insert_unknown_account_type_nullifies_cost_id(
    hass: HomeAssistant,
) -> None:
    """Unknown account type (not ELECTRIC or GAS) → cost_id nullified in _process_account."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: "u", CONF_PASSWORD: "p"},
        options={},
    )
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.dominionsc.coordinator.create_cookie_jar",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.dominionsc.coordinator.async_create_clientsession",
            return_value=MagicMock(),
        ),
    ):
        coord = DominionSCCoordinator(hass, entry)
        coord.api = MagicMock()
        coord.api.get_timezone = MagicMock(return_value="UTC")

    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value={})
    forecast = make_forecast(date.today(), date.today())
    coord.api.async_get_register_reads = AsyncMock(return_value=[])
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coord, "_backfill_statistics", new=AsyncMock()) as m_back,
    ):
        await coord._insert_statistics(["SOLAR"], "123 Main", forecast)
    # Unknown account type → cost_id nullified
    m_back.assert_awaited_once()
    call_meta = m_back.call_args[0][0]
    assert call_meta.cost_id is None


async def test_insert_already_started_backfill_is_skipped(
    coordinator: DominionSCCoordinator,
) -> None:
    """When a backfill is already in flight, the second poll skips the account."""
    coordinator._backfill_initiated["GAS"] = True
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value={})
    forecast = make_forecast(date.today() - timedelta(days=3), date.today())
    with patch("custom_components.dominionsc.coordinator.get_instance", return_value=recorder):
        assert await coordinator._insert_statistics(["GAS"], "address", forecast) == {}


async def test_insert_statistics_backfill_path(
    hass: HomeAssistant,
) -> None:
    """Recorder returns empty → _backfill_statistics is awaited; _update_statistics is not.

    Phase 5: register discovery is called once for a never-backfilled account.
    An empty discovery result correctly falls back to the legacy sole-register path,
    keeping the original assertions intact.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: "t", CONF_PASSWORD: "t", CONF_COST_MODE: COST_MODE_FIXED},
    )
    entry.add_to_hass(hass)
    coord = DominionSCCoordinator(hass, entry)
    coord.api = MagicMock()
    coord.api.get_timezone = MagicMock(return_value="America/New_York")
    coord.api.async_get_register_reads = AsyncMock(return_value=[])
    forecast_mock = MagicMock()
    forecast_mock.start_date = date(2025, 7, 1)
    forecast_mock.end_date = date(2025, 7, 31)
    with (
        patch.object(coord, "_backfill_statistics", new=AsyncMock()) as m_back,
        patch.object(coord, "_update_statistics", new=AsyncMock()) as m_upd,
    ):
        recorder = MagicMock()
        recorder.async_add_executor_job = AsyncMock(return_value={})
        with patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ):
            await coord._insert_statistics(["ELECTRIC"], "123 Main", forecast_mock)
    m_back.assert_awaited()
    m_upd.assert_not_awaited()


# ---------------------------------------------------------------------------
# 5. Statistics pipeline: _backfill_statistics and _update_statistics
# ---------------------------------------------------------------------------


async def test_backfill_default_options(coordinator: DominionSCCoordinator) -> None:
    forecast = make_forecast(date.today() - timedelta(days=2), date.today())
    with patch.object(coordinator, "_process_and_insert_statistics", new=AsyncMock()) as process:
        await coordinator._backfill_statistics(metadata(), {}, forecast)
    process.assert_awaited_once()


async def test_backfill_extended_backfill_without_extended_cost(
    coordinator: DominionSCCoordinator,
) -> None:
    """Extended backfill + no extended cost → cost_start_date set to billing cycle start."""
    coordinator.config_entry._options = {
        CONF_EXTENDED_BACKFILL: True,
        CONF_EXTENDED_COST_BACKFILL: False,
    }
    forecast = make_forecast(date.today() - timedelta(days=2), date.today())
    with patch.object(coordinator, "_process_and_insert_statistics", new=AsyncMock()) as process:
        await coordinator._backfill_statistics(metadata(), {}, forecast)
    assert process.await_args_list[-1].kwargs["cost_start_date"] is None


async def test_backfill_extended_cost_window(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Extended backfill=True + extended_cost=False → cost_start_date = billing cycle start."""
    entry.add_to_hass(hass)
    object.__setattr__(
        entry,
        "options",
        {
            CONF_COST_MODE: COST_MODE_FIXED,
            CONF_EXTENDED_BACKFILL: True,
            CONF_EXTENDED_COST_BACKFILL: False,
        },
    )
    with (
        patch(
            "custom_components.dominionsc.coordinator.create_cookie_jar",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.dominionsc.coordinator.async_create_clientsession",
            return_value=MagicMock(),
        ),
    ):
        coord = DominionSCCoordinator(hass, entry)
    forecast = make_forecast(date.today() - timedelta(days=5), date.today())
    with patch.object(coord, "_process_and_insert_statistics", new=AsyncMock()) as process:
        await coord._backfill_statistics(metadata(), {}, forecast)
    assert process.await_args_list[-1].kwargs["cost_start_date"] == forecast.start_date


async def test_update_statistics_empty_last_stat_returns_early(
    coordinator: DominionSCCoordinator,
) -> None:
    m = metadata()
    with patch.object(coordinator, "_process_and_insert_statistics", new=AsyncMock()) as process:
        await coordinator._update_statistics(m, {}, {}, {}, make_forecast(date.today() - timedelta(days=2)))
    process.assert_not_awaited()


async def test_update_statistics_stale_stat_clamps_start_date(
    coordinator: DominionSCCoordinator,
) -> None:
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value={"consumption": [{"start": 0}]})
    forecast = make_forecast(date.today() - timedelta(days=2))
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coordinator, "_process_and_insert_statistics", new=AsyncMock()) as process,
    ):
        await coordinator._update_statistics(
            metadata(),
            {"consumption": [{"start": 0, "sum": 1}]},
            {"cost": [{"sum": 2}]},
            {},
            forecast,
        )
    assert process.await_args_list[-1].kwargs["start_date"] == forecast.start_date


async def test_update_statistics_current_window_early_return(
    coordinator: DominionSCCoordinator,
) -> None:
    """When all dates are covered and there are no new days, skip the API call."""
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    data_date = date.today() - timedelta(days=1)
    lookback_start = data_date - timedelta(days=5)
    last_dt = datetime.combine(data_date, datetime.min.time()).replace(hour=12, tzinfo=__import__("datetime").timezone.utc)
    rows = [{"start": datetime.combine(lookback_start + timedelta(days=i), datetime.min.time()).timestamp()} for i in range(6)]
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value={"consumption": rows})
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coordinator, "_process_and_insert_statistics", new=AsyncMock()) as process,
        patch(
            "custom_components.dominionsc.coordinator.dt_util.get_default_time_zone",
            return_value=__import__("datetime").timezone.utc,
        ),
    ):
        changed = {}
        await coordinator._update_statistics(
            metadata(cost_id=None),
            {"consumption": [{"start": last_dt, "sum": 5}]},
            {},
            changed,
            make_forecast(date.today() - timedelta(days=20)),
        )
    process.assert_not_awaited()
    assert changed["ELECTRIC"] == last_dt


async def test_update_statistics_dispatches_processing(
    coordinator: DominionSCCoordinator,
) -> None:
    """New days available → _process_and_insert_statistics is awaited."""
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    now = datetime.now().replace(tzinfo=None)
    last = {"consumption": [{"start": now.timestamp(), "sum": 12.5}]}
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value={"consumption": []})
    forecast = make_forecast(date.today() - timedelta(days=10))
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coordinator, "_process_and_insert_statistics", new=AsyncMock()) as process,
    ):
        await coordinator._update_statistics(metadata(), last, {"cost": [{"sum": "bad"}]}, {}, forecast)
    process.assert_awaited_once()


async def test_update_statistics_datetime_start_dispatches(
    coordinator: DominionSCCoordinator,
) -> None:
    """Datetime-typed start field (not a timestamp float) is handled correctly."""
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    forecast = make_forecast(date.today() - timedelta(days=2))
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value={"c": [{"start": datetime.now()}]})
    m = DominionSCStatisticMetadata("GAS", "c", None, MagicMock(), "volume", "ft³")
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coordinator, "_process_and_insert_statistics", new=AsyncMock()) as process,
    ):
        await coordinator._update_statistics(m, {"c": [{"start": datetime.now(), "sum": None}]}, {}, {}, forecast)
    process.assert_awaited()


async def test_update_statistics_new_days_without_missing_dates(
    coordinator: DominionSCCoordinator,
) -> None:
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    data_date = date.today() - timedelta(days=1)
    lookback_start = data_date - timedelta(days=5)
    rows = [{"start": datetime.combine(lookback_start + timedelta(days=i), datetime.min.time())} for i in range(6)]
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value={"consumption": rows})
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coordinator, "_process_and_insert_statistics", new=AsyncMock()) as process,
    ):
        await coordinator._update_statistics(
            metadata(cost_id=None),
            {
                "consumption": [
                    {
                        "start": datetime.combine(lookback_start - timedelta(days=1), datetime.min.time()),
                        "sum": 1,
                    }
                ]
            },
            {},
            {},
            make_forecast(lookback_start - timedelta(days=1)),
        )
    process.assert_awaited_once()


async def test_update_statistics_all_expected_dates_but_new_days(
    coordinator: DominionSCCoordinator,
) -> None:
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    data_date = date.today() - timedelta(days=1)
    start_date = data_date - timedelta(days=5)
    rows = [
        {"start": datetime.combine(start_date - timedelta(days=1) + timedelta(days=i), datetime.min.time())} for i in range(8)
    ]
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value={"consumption": rows})
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coordinator, "_process_and_insert_statistics", new=AsyncMock()) as process,
    ):
        await coordinator._update_statistics(
            metadata(cost_id=None),
            {
                "consumption": [
                    {
                        "start": datetime.combine(start_date - timedelta(days=1), datetime.min.time()),
                        "sum": 1,
                    }
                ]
            },
            {},
            {},
            make_forecast(start_date - timedelta(days=1)),
        )
    process.assert_awaited_once()


async def test_update_statistics_datetime_row_and_new_day(
    coordinator: DominionSCCoordinator,
) -> None:
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    data_date = date.today() - timedelta(days=1)
    old_date = data_date - timedelta(days=2)
    rows = [
        {"start": datetime.combine(old_date, datetime.min.time())},
        {"start": datetime.combine(data_date, datetime.min.time())},
    ]
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(return_value={"consumption": rows})
    with (
        patch(
            "custom_components.dominionsc.coordinator.get_instance",
            return_value=recorder,
        ),
        patch.object(coordinator, "_process_and_insert_statistics", new=AsyncMock()) as process,
    ):
        await coordinator._update_statistics(
            metadata(cost_id=None),
            {"consumption": [{"start": datetime.combine(old_date, datetime.min.time()), "sum": 2}]},
            {},
            {},
            make_forecast(old_date - timedelta(days=1)),
        )
    process.assert_awaited_once()


# ---------------------------------------------------------------------------
# 6. Statistics pipeline: _aggregate_hourly_data
# ---------------------------------------------------------------------------


def test_aggregate_hourly_data_all_paths(coordinator: DominionSCCoordinator) -> None:
    forecast = make_forecast(date.today() - timedelta(days=2), date.today())

    def read(when, consumption):
        return SimpleNamespace(start_time=when, end_time=when + timedelta(hours=1), consumption=consumption)

    first = datetime.now().replace(minute=15, second=0, microsecond=0)
    rows = [read(first, 100), read(first + timedelta(minutes=20), 50)]

    # Default rate-8 path: produces consumption and cost
    cons, costs = coordinator._aggregate_hourly_data(rows, metadata(), forecast, first.date(), True)
    # Exact Wh: 100 + 50 = 150 Wh in the single hour bucket
    assert len(cons) == 1
    hour = first.replace(minute=0)
    assert cons[hour] == 150.0
    # Cost must be non-zero for tiered mode (Rate 8 after its effective date today is post-2026-07)
    assert costs  # dict is non-empty
    assert costs[hour] > 0, f"Expected positive cost, got {costs[hour]}"

    # Fixed rate with future cost_start_date: consumption produced, cost zeroed
    coordinator.config_entry._options = {
        CONF_COST_MODE: COST_MODE_FIXED,
        CONF_FIXED_RATE: 0.2,
    }
    cons, costs = coordinator._aggregate_hourly_data(
        rows,
        metadata(),
        forecast,
        first.date(),
        True,
        cost_start_date=first.date() + timedelta(days=1),
    )
    assert cons
    assert not any(costs.values())

    # Hour already in recorder → skipped, returns empty dicts
    existing = {first.replace(minute=0)}
    assert coordinator._aggregate_hourly_data(rows, metadata(), forecast, first.date(), True, existing_hours=existing) == ({}, {})

    # GAS account with no cost_id → no cost dict
    assert coordinator._aggregate_hourly_data(rows, metadata("GAS", None), forecast, first.date(), False)[1] == {}


def test_aggregate_hourly_data_empty_reads(coordinator: DominionSCCoordinator) -> None:
    forecast = make_forecast(date.today(), date.today())
    assert coordinator._aggregate_hourly_data([], MagicMock(), forecast, date.today(), False) == ({}, {})


def test_aggregate_fixed_cost_path_with_rows(
    coordinator: DominionSCCoordinator,
) -> None:
    object.__setattr__(
        coordinator.config_entry,
        "options",
        {CONF_COST_MODE: COST_MODE_FIXED, CONF_FIXED_RATE: 0.2},
    )
    when = datetime.now().replace(minute=15, second=0, microsecond=0)
    forecast = make_forecast(when.date(), when.date())
    read = SimpleNamespace(start_time=when, end_time=when, consumption=100)
    consumption, costs = coordinator._aggregate_hourly_data([read], metadata(), forecast, when.date(), True)
    assert consumption
    assert costs


def test_aggregate_gas_with_cost_mode_produces_cost_dict(
    coordinator: DominionSCCoordinator,
) -> None:
    """GAS account with CONF_GAS_COST_MODE=rate_32s produces a cost dict."""
    from custom_components.dominionsc.const import (
        CONF_GAS_COST_MODE,
        COST_MODE_RATE_32S,
    )

    object.__setattr__(
        coordinator.config_entry,
        "options",
        {CONF_GAS_COST_MODE: COST_MODE_RATE_32S},
    )
    # Interval: 100 ft³ on 2026-09-01 (after effective date); cost = 1 therm x $2.04149
    when = datetime(2026, 9, 1, 10, 15, 0)
    forecast = make_forecast(when.date(), when.date())
    read = SimpleNamespace(start_time=when, end_time=when, consumption=100.0)
    gas_meta = metadata("GAS", "dominionsc:addr_gas_energy_cost")
    _, costs = coordinator._aggregate_hourly_data([read], gas_meta, forecast, when.date(), False)
    assert len(costs) == 1
    hour = when.replace(minute=0)
    assert abs(costs[hour] - 2.04149) < 1e-6


def test_aggregate_fixed_empty_and_tiered_existing(
    coordinator: DominionSCCoordinator,
) -> None:
    forecast = make_forecast(date.today() - timedelta(days=5), date.today())
    object.__setattr__(
        coordinator.config_entry,
        "options",
        {CONF_COST_MODE: COST_MODE_FIXED, CONF_FIXED_RATE: 0.2},
    )
    assert coordinator._aggregate_hourly_data([], metadata(), forecast, date.today(), True) == ({}, {})
    object.__setattr__(coordinator.config_entry, "options", {CONF_COST_MODE: COST_MODE_RATE_8})
    when = datetime.now().replace(minute=15, second=0, microsecond=0)
    read = SimpleNamespace(start_time=when, end_time=when, consumption=10)
    assert (
        coordinator._aggregate_hourly_data(
            [read],
            metadata(),
            forecast,
            when.date(),
            True,
            existing_hours={when.replace(minute=0)},
        )[0]
        == {}
    )


# ---------------------------------------------------------------------------
# 7. Statistics pipeline: _process_and_insert_statistics and _push_cost_statistics
# ---------------------------------------------------------------------------


async def test_process_cannot_connect_returns_early(
    coordinator: DominionSCCoordinator,
) -> None:
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    m = metadata()
    forecast = make_forecast(date.today() - timedelta(days=10), date.today())
    coordinator.api.async_get_usage_reads = AsyncMock(side_effect=CannotConnect("down"))
    with patch("custom_components.dominionsc.coordinator.async_add_external_statistics") as push:
        await coordinator._process_and_insert_statistics(
            m,
            date.today() - timedelta(days=2),
            date.today() - timedelta(days=1),
            0,
            0,
            None,
            {},
            forecast,
        )
    push.assert_not_called()


async def test_process_api_exception_returns_early(
    coordinator: DominionSCCoordinator,
) -> None:
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    when = datetime.now().replace(minute=0, second=0, microsecond=0)
    forecast = make_forecast(when.date(), when.date())
    coordinator.api.async_get_usage_reads = AsyncMock(side_effect=ApiException("bad", "url"))
    with patch("custom_components.dominionsc.coordinator.async_add_external_statistics") as push:
        await coordinator._process_and_insert_statistics(metadata(), when.date(), when.date(), 0, 0, None, {}, forecast)
    push.assert_not_called()


async def test_process_empty_reads_returns_early(
    coordinator: DominionSCCoordinator,
) -> None:
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    m = metadata()
    forecast = make_forecast(date.today() - timedelta(days=10), date.today())
    coordinator.api.async_get_usage_reads = AsyncMock(return_value=[])
    with patch("custom_components.dominionsc.coordinator.async_add_external_statistics") as push:
        await coordinator._process_and_insert_statistics(
            m,
            date.today() - timedelta(days=2),
            date.today() - timedelta(days=1),
            0,
            0,
            None,
            {},
            forecast,
        )
    push.assert_not_called()


async def test_process_empty_reads_with_last_stat_dt_updates_changed(
    coordinator: DominionSCCoordinator,
) -> None:
    """Empty reads + last_stat_dt set → last_changed updated with last_stat_dt."""
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    last_dt = datetime.now()
    m = metadata()
    forecast = make_forecast(date.today() - timedelta(days=10), date.today())
    coordinator.api.async_get_usage_reads = AsyncMock(return_value=[])
    changed = {}
    await coordinator._process_and_insert_statistics(
        m,
        date.today() - timedelta(days=2),
        date.today() - timedelta(days=1),
        0,
        0,
        last_dt,
        changed,
        forecast,
    )
    assert changed[m.account] == last_dt


async def test_process_zero_consumption_filter(
    coordinator: DominionSCCoordinator,
) -> None:
    """Zero-consumption days are filtered; changed dict is untouched."""
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    when = datetime.now().replace(minute=15, second=0, microsecond=0)
    zero = SimpleNamespace(start_time=when, end_time=when, consumption=0)
    coordinator.api.async_get_usage_reads = AsyncMock(return_value=[zero])
    changed = {}
    await coordinator._process_and_insert_statistics(
        metadata(),
        date.today() - timedelta(days=2),
        date.today() - timedelta(days=1),
        0,
        0,
        None,
        changed,
        make_forecast(date.today() - timedelta(days=10), date.today()),
    )
    assert changed == {}


async def test_process_zero_filter_preserves_existing_last_changed(
    coordinator: DominionSCCoordinator,
) -> None:
    """Zero-consumption filter when last_stat_dt is set: preserves changed entry."""
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    when = datetime.now().replace(minute=0, second=0, microsecond=0)
    coordinator.api.async_get_usage_reads = AsyncMock(
        return_value=[SimpleNamespace(start_time=when, end_time=when, consumption=0)]
    )
    changed = {"ELECTRIC": when}
    await coordinator._process_and_insert_statistics(
        metadata(),
        when.date(),
        when.date(),
        0,
        0,
        when,
        changed,
        make_forecast(when.date(), when.date()),
    )
    assert changed["ELECTRIC"] == when


async def test_process_success_pushes_consumption_and_cost(
    coordinator: DominionSCCoordinator,
) -> None:
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    when = datetime.now().replace(minute=15, second=0, microsecond=0)
    coordinator.api.async_get_usage_reads = AsyncMock(
        return_value=[SimpleNamespace(start_time=when, end_time=when + timedelta(hours=1), consumption=100)]
    )
    forecast = make_forecast(when.date() - timedelta(days=1), when.date())
    hour = when.replace(minute=0)
    with (
        patch.object(
            coordinator,
            "_aggregate_hourly_data",
            return_value=({hour: 100.0}, {hour: 0.25}),
        ),
        patch("custom_components.dominionsc.coordinator.async_add_external_statistics") as push,
    ):
        changed = {}
        await coordinator._process_and_insert_statistics(metadata(), when.date(), when.date(), 0, 0, None, changed, forecast)
    assert push.call_count == 2
    assert changed["ELECTRIC"] == when + timedelta(hours=1)


async def test_process_gas_does_not_push_cost(
    coordinator: DominionSCCoordinator,
) -> None:
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    when = datetime.now().replace(minute=15, second=0, microsecond=0)
    coordinator.api.async_get_usage_reads = AsyncMock(
        return_value=[SimpleNamespace(start_time=when, end_time=when + timedelta(hours=1), consumption=100)]
    )
    hour = when.replace(minute=0)
    with (
        patch.object(
            coordinator,
            "_aggregate_hourly_data",
            return_value=({hour: 100.0}, {hour: 0.0}),
        ),
        patch("custom_components.dominionsc.coordinator.async_add_external_statistics") as push,
    ):
        await coordinator._process_and_insert_statistics(
            metadata("GAS", "dummy"),
            when.date(),
            when.date(),
            50,
            0,
            when,
            {},
            make_forecast(when.date(), when.date()),
            existing_hours={when - timedelta(hours=1)},
        )
    assert push.call_count == 1


async def test_process_gas_with_cost_mode_pushes_cost_statistics(
    coordinator: DominionSCCoordinator,
) -> None:
    """GAS account with cost_id set and positive cost → 2 push calls (consumption + cost)."""
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    when = datetime.now().replace(minute=15, second=0, microsecond=0)
    coordinator.api.async_get_usage_reads = AsyncMock(
        return_value=[SimpleNamespace(start_time=when, end_time=when + timedelta(hours=1), consumption=100)]
    )
    hour = when.replace(minute=0)
    with (
        patch.object(
            coordinator,
            "_aggregate_hourly_data",
            # Non-zero cost → should trigger cost push
            return_value=({hour: 100.0}, {hour: 2.04149}),
        ),
        patch("custom_components.dominionsc.coordinator.async_add_external_statistics") as push,
    ):
        await coordinator._process_and_insert_statistics(
            metadata("GAS", "dominionsc:addr_gas_energy_cost"),
            when.date(),
            when.date(),
            50,
            0,
            when,
            {},
            make_forecast(when.date(), when.date()),
        )
    # Two push calls: one for consumption, one for cost
    assert push.call_count == 2


async def test_process_zero_filter_and_no_aggregate_output(
    coordinator: DominionSCCoordinator,
) -> None:
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    when = datetime.now().replace(minute=15, second=0, microsecond=0)
    rows = [
        SimpleNamespace(start_time=when, end_time=when, consumption=0),
        SimpleNamespace(
            start_time=when + timedelta(days=1),
            end_time=when + timedelta(days=1, hours=1),
            consumption=1,
        ),
    ]
    coordinator.api.async_get_usage_reads = AsyncMock(return_value=rows)
    with patch.object(coordinator, "_aggregate_hourly_data", return_value=({}, {})):
        changed = {"ELECTRIC": when}
        await coordinator._process_and_insert_statistics(
            metadata(),
            when.date(),
            when.date(),
            0,
            0,
            when,
            changed,
            make_forecast(when.date(), when.date()),
        )
    assert changed["ELECTRIC"] == when


async def test_process_empty_aggregate_output_without_last_stat(
    coordinator: DominionSCCoordinator,
) -> None:
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    when = datetime.now().replace(minute=0, second=0, microsecond=0)
    coordinator.api.async_get_usage_reads = AsyncMock(
        return_value=[SimpleNamespace(start_time=when, end_time=when, consumption=1)]
    )
    with patch.object(coordinator, "_aggregate_hourly_data", return_value=({}, {})):
        changed = {}
        await coordinator._process_and_insert_statistics(
            metadata(),
            when.date(),
            when.date(),
            0,
            0,
            None,
            changed,
            make_forecast(when.date(), when.date()),
        )
    assert changed == {}


async def test_process_empty_aggregate_output_with_last_stat(
    coordinator: DominionSCCoordinator,
) -> None:
    """Aggregate returns nothing but last_stat_dt is set → last_changed is updated."""
    coordinator.api.get_timezone = MagicMock(return_value="UTC")
    when = datetime.now().replace(minute=0, second=0, microsecond=0)
    coordinator.api.async_get_usage_reads = AsyncMock(
        return_value=[SimpleNamespace(start_time=when, end_time=when, consumption=5)]
    )
    changed = {}
    with patch.object(coordinator, "_aggregate_hourly_data", return_value=({}, {})):
        await coordinator._process_and_insert_statistics(
            metadata(),
            when.date(),
            when.date(),
            0,
            0,
            when,
            changed,
            make_forecast(when.date(), when.date()),
        )
    assert changed["ELECTRIC"] == when


def test_push_cost_statistics(coordinator: DominionSCCoordinator) -> None:
    with patch("custom_components.dominionsc.coordinator.async_add_external_statistics") as push:
        coordinator._push_cost_statistics("cost", "Cost", [], "test", 0)
    push.assert_called_once()


# ---------------------------------------------------------------------------
# Additional: aggregate_hourly_data — skipped hours and cost_start_date gate
# ---------------------------------------------------------------------------


def test_aggregate_skipped_hours_contribute_to_cumulative_wh(
    coordinator: DominionSCCoordinator,
) -> None:
    """Already-recorded hours increment cumulative_wh so tier calculations stay correct.

    Scenario: first hour (800 Wh) is already in the recorder. The second hour
    (1 Wh) should be priced at the *over-boundary* rate because cumulative_wh
    was incremented by the skipped first hour. If the skip did not accumulate,
    the second hour would be priced at the under-boundary rate instead.
    """
    from custom_components.dominionsc.const import COST_MODE_RATE_8

    object.__setattr__(
        coordinator.config_entry,
        "options",
        {CONF_COST_MODE: COST_MODE_RATE_8},
    )
    # Two intervals in the same hour, separated so each maps to its own hour.
    hour1 = datetime(2026, 8, 1, 10, 0, 0)  # already recorded, 800_000 Wh
    hour2 = datetime(2026, 8, 1, 11, 0, 0)  # new, 1 Wh

    existing = {hour1}
    forecast = make_forecast(date(2026, 7, 1), date(2026, 8, 31))

    read1 = SimpleNamespace(start_time=hour1, end_time=hour1, consumption=800_000.0)
    read2 = SimpleNamespace(start_time=hour2, end_time=hour2, consumption=1.0)

    # Act
    cons, costs = coordinator._aggregate_hourly_data(
        [read1, read2],
        metadata(),
        forecast,
        hour1.date(),
        True,
        existing_hours=existing,
    )

    # Assert: hour1 skipped, hour2 present
    assert hour1 not in cons
    assert hour2 in cons
    assert cons[hour2] == 1.0

    # The cost for 1 Wh must use the over-boundary rate (cumulative was 800_000 from skip)
    # Cost at over-boundary: 1 Wh x (summer_over_per_wh for RATE_8 current)
    # Regardless of exact rate, it should be strictly greater than zero
    assert hour2 in costs
    assert costs[hour2] > 0

    # For contrast: cost for 1 Wh at zero cumulative (under-boundary) would equal the
    # under rate, while at 800_000 cumulative it equals the over rate. Verify they differ.
    cost_under_boundary = _calculate_cost_for_wh(1, hour2, 0, COST_MODE_RATE_8, 0, RATE_8)
    cost_over_boundary = _calculate_cost_for_wh(1, hour2, 800_000, COST_MODE_RATE_8, 0, RATE_8)
    assert abs(cost_under_boundary - cost_over_boundary) > 1e-12
    assert abs(costs[hour2] - cost_over_boundary) < 1e-9


def test_aggregate_cost_start_date_gate(coordinator: DominionSCCoordinator) -> None:
    """Intervals before cost_start_date produce no cost row but still count toward cumulative_wh.

    Two hours on different days:
      - hour1 is on day1 (before cost_start_date = day2): 50 Wh, no cost row.
      - hour2 is on day2 (on/after cost_start_date): 100 Wh, has cost row.
    """
    from custom_components.dominionsc.const import CONF_FIXED_RATE, COST_MODE_FIXED

    object.__setattr__(
        coordinator.config_entry,
        "options",
        {CONF_COST_MODE: COST_MODE_FIXED, CONF_FIXED_RATE: 0.15},
    )
    # Use a fixed rate for simplicity (no tier boundary complications).
    # hour1 is on July 30 (before cost_start = August 1).
    # hour2 is on August 1 (on/after cost_start).
    hour1 = datetime(2026, 7, 30, 10, 0, 0)
    hour2 = datetime(2026, 8, 1, 10, 0, 0)
    cost_start = date(2026, 8, 1)

    forecast = make_forecast(date(2026, 7, 1), date(2026, 8, 31))

    read1 = SimpleNamespace(start_time=hour1, end_time=hour1, consumption=50.0)
    read2 = SimpleNamespace(start_time=hour2, end_time=hour2, consumption=100.0)

    # Act
    cons, costs = coordinator._aggregate_hourly_data(
        [read1, read2],
        metadata(),
        forecast,
        hour1.date(),
        True,
        cost_start_date=cost_start,
    )

    # Assert consumption: both hours recorded (cost gate does not affect consumption)
    assert cons[hour1] == 50.0
    assert cons[hour2] == 100.0

    # Assert cost: only hour2 has a cost row (hour1 is before cost_start_date)
    assert hour1 not in costs
    assert hour2 in costs
    # Fixed rate: cost = 100 Wh x $0.15/kWh = $0.015
    assert abs(costs[hour2] - 100 * 0.15 / 1000) < 1e-9
