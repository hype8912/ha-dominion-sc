"""
Replay a year of real Dominion data through the integration and compare it with real bills.

The captures and bill figures are personal data, so they live outside the repository and
these tests skip without them. Set ``DOMINIONSC_VALIDATION_DIR`` to a folder holding
``bills.json``; the default is ``../validation`` next to this checkout.

The real coordinator and recorder are used. Only the Dominion API is replaced, by one that
serves the captured Green Button XML.

Run with ``-s`` to see the comparison tables.
"""

import json
import logging
import os
from dataclasses import replace
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from dominionsc import Forecast
from dominionsc.parsers.greenbutton import parse_registers
from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder.statistics import list_statistic_ids, statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.dominionsc.const import (
    CONF_COST_MODE,
    CONF_EXTENDED_BACKFILL,
    CONF_EXTENDED_COST_BACKFILL,
    CONF_GAS_COST_MODE,
    COST_MODE_RATE_5,
    DOMAIN,
)
from custom_components.dominionsc.coordinator import DominionSCCoordinator
from custom_components.dominionsc.rates import GAS_RATE_PLAN_REGISTRY

DATA_DIR = Path(os.environ.get("DOMINIONSC_VALIDATION_DIR", Path(__file__).parents[2] / "validation"))
BILLS = DATA_DIR / "bills.json"
TIMEZONE = "America/New_York"
ADDRESS = "replay"

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(not BILLS.is_file(), reason=f"no local validation data at {BILLS}"),
]


# The recorder has to be set up before ``hass``, so switch off the shared autouse
# fixtures that would create ``hass`` first or mock the recorder away.
@pytest.fixture(autouse=True)
def mock_recorder() -> None:
    """Use the real recorder in this module."""


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> None:
    """The coordinator is built directly, so no integration loading is needed."""


def _bills() -> dict:
    return json.loads(BILLS.read_text())


@lru_cache
def _registers(account: str) -> tuple:
    xml = (DATA_DIR / _bills()["captures"][account]).read_text()
    return tuple(parse_registers(xml, TIMEZONE))


class CapturedApi:
    """Stand-in for the Dominion client that serves the captured year."""

    def __init__(self) -> None:
        """Build the forecast for the cycle that was current at capture time."""
        cycle = _bills()["current_cycle"]
        self.forecast = Forecast(
            start_date=date.fromisoformat(cycle["start"]),
            end_date=date.fromisoformat(cycle["end"]),
            current_date=date.fromisoformat(_bills()["today"]) - timedelta(days=1),
            cost_to_date=0.0,
            forecasted_cost=0.0,
            typical_cost=None,
        )
        self.async_login = AsyncMock()
        self.async_get_accounts = AsyncMock(return_value=(["ELECTRIC", "GAS"], ADDRESS))
        self.async_get_forecast = AsyncMock(return_value=self.forecast)

    def get_timezone(self) -> str:
        """Return the utility's timezone."""
        return TIMEZONE

    async def async_get_register_reads(self, account: str, start: datetime, end: datetime) -> list:
        """Return each register's reads for the requested days."""
        first, last = start.date(), end.date()
        return [
            replace(register, reads=[r for r in register.reads if first <= r.start_time.date() <= last])
            for register in _registers(account)
        ]

    async def async_get_usage_reads(self, account: str, start: datetime, end: datetime) -> list:
        """Return all registers' reads merged."""
        return [read for register in await self.async_get_register_reads(account, start, end) for read in register.reads]


@pytest.fixture
async def replayed(recorder_mock: Recorder, hass: HomeAssistant, freezer):
    """Run a first-time extended backfill, then a second poll, and return the second result."""
    # A year of inserts is unreadably slow and loud with SQL and integration logging on.
    for name in ("sqlalchemy.engine", "custom_components.dominionsc"):
        logging.getLogger(name).setLevel(logging.WARNING)
    await hass.config.async_set_time_zone(TIMEZONE)
    freezer.move_to(f"{_bills()['today']} 20:00:00-05:00")
    gas_mode = next(key for key, plan in GAS_RATE_PLAN_REGISTRY.items() if plan.code.upper().endswith("32S"))
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"username": "u", "password": "p"},
        options={
            CONF_COST_MODE: COST_MODE_RATE_5,
            CONF_GAS_COST_MODE: gas_mode,
            CONF_EXTENDED_BACKFILL: True,
            CONF_EXTENDED_COST_BACKFILL: True,
        },
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.dominionsc.coordinator.create_cookie_jar", return_value=MagicMock()),
        patch("custom_components.dominionsc.coordinator.async_create_clientsession", return_value=MagicMock()),
    ):
        coordinator = DominionSCCoordinator(hass, entry)
    coordinator.api = CapturedApi()

    await coordinator._async_update_data()
    await async_wait_recording_done(hass)
    data = await coordinator._async_update_data()
    await async_wait_recording_done(hass)
    return data


async def _changes(hass: HomeAssistant, account: str, kind: str, after: str, through: str) -> list[float]:
    """Total change per statistic (one per register) over a billing cycle."""
    known = await get_instance(hass).async_add_executor_job(list_statistic_ids, hass)
    ids = {
        item["statistic_id"]
        for item in known
        if f"_{account.lower()}_" in item["statistic_id"] and item["statistic_id"].endswith(f"_energy_{kind}")
    }
    assert ids, f"no {account} {kind} statistics were written"
    start = dt_util.start_of_local_day(date.fromisoformat(after) + timedelta(days=1))
    end = dt_util.start_of_local_day(date.fromisoformat(through) + timedelta(days=1))
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, start, end, ids, "hour", None, {"change"}
    )
    return [sum(row.get("change") or 0.0 for row in series) for series in rows.values()]


def _report(title: str, header: str, lines: list[str]) -> None:
    print(f"\n{title}\n{header}\n" + "\n".join(lines))  # noqa: T201


async def test_current_cycle_sensors(replayed) -> None:
    """The cycle usage sensors read back the capture, with solar export netted off."""
    cycle = _bills()["current_cycle"]
    assert replayed.electric_cycle_kwh == pytest.approx(cycle["electric_net_kwh"], abs=0.1)
    assert replayed.gas_cycle_usage == pytest.approx(cycle["gas_ft3"], abs=1)


async def test_usage_matches_bills(replayed, hass: HomeAssistant) -> None:
    """Recorded usage per billing cycle matches the meter figures on each bill."""
    lines, wrong = [], []
    for bill in _bills()["electric"]:
        totals = await _changes(hass, "ELECTRIC", "consumption", bill["after"], bill["through"])
        imported = sum(t for t in totals if t > 0) / 1000
        exported = -sum(t for t in totals if t < 0) / 1000
        off = abs(imported - bill["import_kwh"]) > 1.5 or abs(exported - bill["export_kwh"]) > 1.5
        note = bill["known_gap"] or ("MISMATCH" if off else "")
        lines.append(f"{bill['name']:18} {bill['import_kwh']:5} {imported:7.1f} {bill['export_kwh']:5} {exported:7.1f}  {note}")
        if off and not bill["known_gap"]:
            wrong.append(f"electric {bill['name']}")
    _report("ELECTRIC kWh", "bill               import  stored export  stored", lines)

    lines = []
    for bill in _bills()["gas"]:
        ccf = sum(await _changes(hass, "GAS", "consumption", bill["after"], bill["through"])) / 100
        lines.append(f"{bill['name']:18} {bill['ccf']:4} {ccf:7.2f}")
        # The meter reports whole CCF.
        if abs(ccf - bill["ccf"]) > 0.5:
            wrong.append(f"gas {bill['name']}")
    _report("GAS CCF", "bill                CCF  stored", lines)
    assert not wrong


async def _compare_charges(hass: HomeAssistant, account: str, bills: list[dict]) -> None:
    lines, wrong = [], []
    for bill in bills:
        cost = sum(await _changes(hass, account, "cost", bill["after"], bill["through"]))
        lines.append(f"{bill['name']:18} {bill['charges']:8.2f} {cost:8.2f} {cost - bill['charges']:+8.2f}")
        if abs(cost - bill["charges"]) > 1.0 and not (bill.get("known_gap") or bill.get("known_cost_gap")):
            wrong.append(bill["name"])
    _report(f"{account} charges", "bill                 billed   stored     diff", lines)
    assert not wrong, f"more than $1 from the bill: {wrong}"


async def test_electric_cost_matches_bills(replayed, hass: HomeAssistant) -> None:
    """Stored electric cost per billing cycle is within $1 of the bill."""
    # Solar Choice time-of-use billing starts with the cycle after Dec 31.
    await _compare_charges(hass, "ELECTRIC", _bills()["electric"][1:])


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="gas cost omits the basic charge and bill adjustments")
async def test_gas_cost_matches_bills(replayed, hass: HomeAssistant) -> None:
    """Stored gas cost per billing cycle is within $1 of the bill."""
    await _compare_charges(hass, "GAS", _bills()["gas"])
