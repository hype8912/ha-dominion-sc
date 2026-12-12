"""
Coordinator for the dominionsc integration.

This is the **heart** of the integration. The
:class:`DominionSCCoordinator` owns all communication with the Dominion API,
processes usage data, and writes statistics into the HA recorder.

Responsibilities
----------------
1. **Authentication**: re-logs in on every poll cycle (sessions are short-lived).
2. **Data fetching**: retrieves account list, billing forecast, and usage intervals.
3. **Statistics insertion**: inserts hourly energy consumption and cost statistics
   into the HA recorder via ``async_add_external_statistics``. These appear in
   the Energy Dashboard.
4. **Register discovery** (Phase 5): for ELECTRIC accounts that have never been
   backfilled, performs a one-time look-back to count physical meter registers.
   Net-metered solar accounts have two registers (grid delivery + solar export)
   and receive separate statistic series for each.
5. **Backfill vs incremental update**: on first setup, loads data from the
   billing-cycle start (or up to 365 days if extended backfill is enabled). On
   subsequent polls, performs incremental updates with a short lookback window
   to fill any gaps from late-arriving API data.
6. **Historic cost recalculation**: when the user changes cost mode, can
   re-price all stored consumption rows for a chosen date range using the new
   rate schedule.

Statistics data flow
--------------------
::

    Dominion API (dominionsc library)
            |
    _async_update_data()
            |
    _insert_statistics(accounts, service_addr, forecast)
            |
         for each account:
            |
    _insert_statistics()  ─── checks recorder for legacy statistic ID
            |                  ─── if no legacy stat AND no backfill in flight:
            |                       calls _discover_registers() [once only]
            |
    _process_account()   ─── backfill or incremental update decision
            |
    _backfill_statistics()         OR      _update_statistics()
            |                                      |
    _process_and_insert_statistics() ──────────────┘
            |
        async_get_usage_reads() / async_get_register_reads()
            |
        _aggregate_hourly_data()  (wrapper -> aggregation.py)
            |
        async_add_external_statistics()  -> HA recorder

Module-level re-exports
-----------------------
The data models and pure helpers that were originally in this file now live in
:mod:`.models`, :mod:`.cost`, :mod:`.aggregation`, and
:mod:`.statistics_ids`. They are re-exported here via ``__all__`` so that
existing imports of ``from ...coordinator import <name>`` continue to work
without change. See docs/REFACTOR_PLAN.md for the full migration history.
"""

import asyncio
import logging
import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from string import Template
from typing import Any, cast

from dominionsc import (
    BillingCycle,
    DominionSC,
    Forecast,
    RatePlan,
    TimeOfUseCharge,
    create_cookie_jar,
    estimate_billing_cycles,
)
from dominionsc.exceptions import ApiException, CannotConnect, InvalidAuth, MfaChallenge
from dominionsc.models.register_reads import RegisterReads
from homeassistant.components import persistent_notification
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    list_statistic_ids,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter

from .aggregation import aggregate_hourly_data
from .const import (
    CONF_EXTENDED_BACKFILL,
    CONF_EXTENDED_COST_BACKFILL,
    CONF_LOGIN_DATA,
    CONF_PILOT_ID,
    CONF_SERVICE_ADDR,
    COST_MODE_NONE,
    DOMAIN,
    EXTENDED_BACKFILL_DAYS,
    LOOKBACK_DAYS,
)
from .cost import IntervalCostCalculator, _resolve_cost_config, _resolve_gas_cost_config, meter_unit_for
from .models import (
    DominionSCAccountData,
    DominionSCData,
    DominionSCStatisticMetadata,
)
from .net_billing import net_billing_costs
from .statistics_ids import _build_register_statistic_ids, _build_statistic_ids

_LOGGER = logging.getLogger(__name__)

type DominionSCConfigEntry = ConfigEntry[DominionSCCoordinator]

# Re-exported for backward compatibility. The dataclasses now live in
# models/, the cost-config helpers in cost.py, and statistic-id construction
# in statistics_ids.py; existing imports of ``from ...coordinator import
# <name>`` continue to resolve via these re-exports.
__all__: list[str] = [
    "DominionSCAccountData",
    "DominionSCConfigEntry",
    "DominionSCCoordinator",
    "DominionSCData",
    "DominionSCStatisticMetadata",
    "_build_register_statistic_ids",
    "_build_statistic_ids",
    "_resolve_cost_config",
    "_resolve_gas_cost_config",
]


# ---------------------------------------------------------------------------
# The pure helpers (statistic-id construction, cost config) that previously
# lived here now live in statistics_ids.py and cost.py, and are re-exported
# above for backward compatibility. Billing-cycle estimation and pricing come
# from the dominion-sc-power library.
# ---------------------------------------------------------------------------


class DominionSCCoordinator(DataUpdateCoordinator[DominionSCData]):
    """
    Fetch DominionSC data, update sensors, and insert long-term statistics.

    This coordinator acts as the single owner of:
    - The Dominion API client instance.
    - The backfill-tracking state (which accounts have had their initial
      statistics load started).
    - The recalculation lock (prevents concurrent historic cost recalculations).

    It extends HA's ``DataUpdateCoordinator`` with a 6-hour polling interval.
    The base class handles debouncing, listener notification, and error-state
    management automatically.
    """

    config_entry: DominionSCConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: DominionSCConfigEntry,
    ) -> None:
        """
        Initialize the coordinator and create the API client.

        Args:
            hass:         The Home Assistant instance.
            config_entry: The config entry holding credentials and options.

        """
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            # Dominion's data is updated once daily. Poll every 6 hours so
            # we are at most 6 hours behind without hammering the API.
            update_interval=timedelta(hours=6),
        )
        # Long-lived API client. The session is re-authenticated on every poll
        # cycle because Dominion sessions expire after a few minutes of inactivity.
        self.api = DominionSC(
            async_create_clientsession(hass, cookie_jar=create_cookie_jar()),
            config_entry.data[CONF_USERNAME],
            config_entry.data[CONF_PASSWORD],
            # Cached TFA session token. Passing it allows the API client to
            # skip the MFA challenge on re-authentication calls.
            config_entry.data.get(CONF_LOGIN_DATA),
            # Bidgely pilot ID override, if the user changed it from the
            # library's default (see const.CONF_PILOT_ID). None for installs
            # that never set it, which falls back to the library's default.
            pilot_id=config_entry.data.get(CONF_PILOT_ID),
        )
        # Maps a "backfill key" (account or account:usage_point_id) to True
        # while the initial statistics backfill has been submitted to the
        # recorder but not yet committed. Prevents a second poll from starting
        # a duplicate backfill before the first one is visible in the recorder.
        self._backfill_initiated: dict[str, bool] = {}

        # Held for the full duration of an async_recalculate_historic_costs
        # call. The options flow inspects this lock and blocks a second
        # recalculation from starting while one is already in progress.
        self.recalculation_lock = asyncio.Lock()

        @callback
        def _dummy_listener() -> None:
            """
            No-op listener that keeps the coordinator alive.

            Without at least one listener the base class stops calling
            ``_async_update_data`` after the first poll. Accounts without a
            billing forecast produce no sensor entities, which would otherwise
            leave no listeners registered and halt statistics updates.
            """

        # Registering the dummy listener ensures the coordinator keeps polling
        # even when no sensor entities are present (e.g. forecast unavailable).
        self.async_add_listener(_dummy_listener)

    async def _async_update_data(
        self,
    ) -> DominionSCData:
        """
        Fetch account data from the Dominion API and insert statistics.

        Called every 6 hours by the base coordinator. The sequence is:
        1. Re-authenticate (sessions are short-lived).
        2. Fetch accounts and billing forecast.
        3. Call ``_insert_statistics`` to upsert hourly consumption / cost data
           into the HA recorder.
        4. Return a :class:`~.models.DominionSCData` snapshot for sensors.

        Raises:
            :class:`~homeassistant.exceptions.ConfigEntryAuthFailed`: on
                ``InvalidAuth`` or ``MfaChallenge`` — triggers HA's built-in
                re-auth flow so the user is prompted to re-enter credentials.
            :class:`~homeassistant.helpers.update_coordinator.UpdateFailed`:
                on ``CannotConnect`` — HA will retry on the next interval.

        """
        try:
            # Sessions expire after a few minutes. Since we only poll every
            # 6 hours, always treat the previous session as expired and
            # re-authenticate unconditionally.
            _LOGGER.debug("API: async_login")
            await self.api.async_login()
        except (InvalidAuth, MfaChallenge) as err:
            _LOGGER.error("Error during login: %s", err)
            raise ConfigEntryAuthFailed from err
        except CannotConnect as err:
            _LOGGER.error("Error during login: %s", err)
            raise UpdateFailed from err
        except ApiException as err:
            _LOGGER.error("Error during login: %s", err)
            raise

        # The library annotates this as ``list[list[str] | str]``; it is really a
        # ``[accounts, service_addr]`` pair.
        accounts, live_service_addr = cast("tuple[list[str], str]", await self.api.async_get_accounts())

        # Use the service address locked in entry.data at initial setup for all
        # statistic-ID construction. This prevents IDs from silently changing if
        # the Dominion API returns a different address format on a later poll.
        # Falls back to the live API value for installs that predate this field.
        canonical_addr = self.config_entry.data.get(CONF_SERVICE_ADDR) or live_service_addr

        try:
            _LOGGER.debug("API: async_get_forecast")
            forecast = await self.api.async_get_forecast()
        except CannotConnect as err:
            _LOGGER.error("Error getting forecast: %s", err)
            raise UpdateFailed from err
        except ApiException as err:
            _LOGGER.error("Error getting forecast: %s", err)
            raise

        _LOGGER.debug("Updating sensor data with: %s", forecast)

        # Because DominionSC provides historical usage with a delay of a couple of days
        # we need to insert data into statistics.
        last_changed_per_account = await self._insert_statistics(accounts, canonical_addr, forecast)

        # Net billing waits for the recorder queue to drain. During startup the
        # recorder does not drain until HA has finished starting, and HA waits for
        # this setup to finish, so waiting here deadlocks until bootstrap times out.
        # Defer it until HA has started.
        options = self.config_entry.options

        async def _apply_net_billing_when_started(_hass: HomeAssistant) -> None:
            try:
                await self._async_apply_net_billing(canonical_addr, accounts, forecast, options)
            except Exception:
                _LOGGER.exception("Deferred net billing failed")

        if self.hass.is_running:
            await self._async_apply_net_billing(canonical_addr, accounts, forecast, options)
        else:
            self.config_entry.async_on_unload(
                async_at_started(
                    self.hass,
                    lambda hass: self.config_entry.async_create_background_task(
                        hass, _apply_net_billing_when_started(hass), "dominionsc_net_billing"
                    ),
                )
            )

        # Build account-specific data dictionary
        account_data = {
            account: DominionSCAccountData(
                account=account,
                last_changed=last_changed_per_account.get(account),
            )
            for account in accounts
        }

        gas_cost_to_date = await self._async_gas_cycle_cost(canonical_addr, accounts, forecast)
        electric_cycle_kwh = await self._async_electric_cycle_kwh(canonical_addr, accounts, forecast)
        gas_cycle_usage = await self._async_gas_cycle_usage(canonical_addr, accounts, forecast)

        # Return combined struct with accounts and shared data
        return DominionSCData(
            accounts=account_data,
            forecast=forecast,
            service_addr_account_no=live_service_addr,
            last_updated=dt_util.utcnow(),
            gas_cost_to_date=gas_cost_to_date,
            electric_cycle_kwh=electric_cycle_kwh,
            gas_cycle_usage=gas_cycle_usage,
        )

    async def _async_electric_cycle_kwh(
        self,
        service_addr: str,
        accounts: list[str],
        forecast: Forecast | None,
    ) -> float | None:
        """
        Sum electric consumption statistics since the billing cycle started, in kWh.

        Feeds both the ``electric_cycle_usage`` sensor (any plan) and tier
        selection for tiered plans. Electric consumption statistics are stored in
        Wh. See :meth:`_async_cycle_usage` for the caveats.
        """
        total = await self._async_cycle_usage(service_addr, "ELECTRIC", accounts, forecast)
        return None if total is None else total / 1000.0

    async def _async_gas_cycle_usage(
        self,
        service_addr: str,
        accounts: list[str],
        forecast: Forecast | None,
    ) -> float | None:
        """Sum gas consumption statistics (stored in ft³) since the billing cycle started."""
        return await self._async_cycle_usage(service_addr, "GAS", accounts, forecast)

    async def _async_gas_cycle_cost(
        self,
        service_addr: str,
        accounts: list[str],
        forecast: Forecast | None,
    ) -> float | None:
        """
        Sum gas cost statistics since the billing cycle started, in USD.

        ``None`` when no gas rate plan is selected, or for the reasons given in
        :meth:`_async_cycle_total`.
        """
        gas_cost_mode, _ = _resolve_gas_cost_config(self.config_entry.options)
        if "GAS" not in accounts or forecast is None or gas_cost_mode == COST_MODE_NONE:
            return None
        _, cost_id, _ = _build_statistic_ids(service_addr, "GAS")
        return await self._async_cycle_total(cost_id, forecast)

    async def _async_cycle_usage(
        self,
        service_addr: str,
        account: str,
        accounts: list[str],
        forecast: Forecast | None,
    ) -> float | None:
        """
        Sum an account's consumption statistics since the billing cycle started.

        Reads the legacy (sole-register) statistic id. Multi-register
        installs have none, so their per-register statistics are added together;
        export registers are negative, which makes the result net usage, as the
        bill reports it. See :meth:`_async_cycle_total`.
        """
        if account not in accounts or forecast is None:
            return None
        consumption_id, _, _ = _build_statistic_ids(service_addr, account)
        total = await self._async_cycle_total(consumption_id, forecast)
        if total is not None:
            return total

        totals = [
            await self._async_cycle_total(register_id, forecast) for register_id in await self._async_register_ids(consumption_id)
        ]
        found = [value for value in totals if value is not None]
        return sum(found) if found else None

    async def _async_statistic_names(self) -> dict[str, str | None]:
        """Return every statistic id the recorder knows, with its display name."""
        known = await get_instance(self.hass).async_add_executor_job(list_statistic_ids, self.hass)
        return {item["statistic_id"]: item.get("name") for item in known}

    async def _async_register_ids(self, consumption_id: str) -> list[str]:
        """Return the per-register statistic ids that exist beside the legacy *consumption_id*."""
        pattern = re.compile(re.escape(consumption_id.removesuffix("_energy_consumption")) + r"_\w+_energy_consumption")
        return [statistic_id for statistic_id in await self._async_statistic_names() if pattern.fullmatch(statistic_id)]

    async def _async_rows(self, ids: set[str], start: datetime, end: datetime | None, field: str) -> dict:
        """Read hourly statistic rows from the recorder."""
        return await get_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, start, end, ids, "hour", None, {field}
        )

    async def _async_apply_net_billing(
        self,
        service_addr: str,
        accounts: list[str],
        forecast: Forecast | None,
        options: Mapping[str, Any],
        since: date | None = None,
    ) -> None:
        """
        Replace a solar account's hourly electric cost with net-billed cost.

        Netting spans both meter registers and whole billing cycles, so it is worked
        out from all stored consumption rather than per fetched register. The result
        goes on the import register's cost statistic (the only one for a merged
        series). Does nothing without a time-of-use plan or without any export.

        Args:
            service_addr: Service address used to build statistic IDs.
            accounts:     Account types on the address.
            forecast:     Current forecast, the anchor for billing-cycle estimates.
            options:      Options holding the electric cost mode.
            since:        Rewrite from this date (recalculation). By default, from
                          where the existing cost series starts.

        """
        _, _, plan = _resolve_cost_config(options)
        if "ELECTRIC" not in accounts or forecast is None or plan is None:
            return
        if not any(isinstance(charge, TimeOfUseCharge) for charge in plan.charges):
            return

        # This poll's rows are only queued so far; wait until they can be read.
        await get_instance(self.hass).async_block_till_done()

        legacy_id, _, _ = _build_statistic_ids(service_addr, "ELECTRIC")
        epoch = dt_util.utc_from_timestamp(0)
        series = await self._async_rows({legacy_id, *await self._async_register_ids(legacy_id)}, epoch, None, "state")
        hourly: dict[float, float] = {}
        imported: dict[str, float] = {}
        has_export = False
        for statistic_id, rows in series.items():
            for row in rows:
                wh = row.get("state") or 0.0
                hourly[row["start"]] = hourly.get(row["start"], 0.0) + wh
                imported[statistic_id] = imported.get(statistic_id, 0.0) + max(wh, 0.0)
                has_export = has_export or wh < 0
        if not has_export:
            return

        main_id = max(imported, key=lambda statistic_id: imported[statistic_id])
        cost_id = main_id.removesuffix("_energy_consumption") + "_energy_cost"
        tz = await dt_util.async_get_time_zone(self.api.get_timezone())
        hours = [(datetime.fromtimestamp(start, tz=tz), hourly[start] / 1000) for start in sorted(hourly)]
        cycles = estimate_billing_cycles(forecast, earliest=hours[0][0].date(), latest=date.today())
        costs = net_billing_costs(hours, plan, cycles)

        stored = (await self._async_rows({cost_id}, epoch, None, "sum")).get(cost_id, [])
        if since is None:
            if stored:
                since = datetime.fromtimestamp(stored[0]["start"], tz=tz).date()
            elif options.get(CONF_EXTENDED_BACKFILL) and options.get(CONF_EXTENDED_COST_BACKFILL):
                since = hours[0][0].date()
            else:
                since = forecast.start_date

        stored_sums = {row["start"]: row.get("sum") or 0.0 for row in stored}
        running = next(
            (row.get("sum") or 0.0 for row in reversed(stored) if datetime.fromtimestamp(row["start"], tz=tz).date() < since),
            0.0,
        )
        statistics: list[StatisticData] = []
        for when, cost in costs:
            if when.date() < since:
                continue
            running += cost
            previous = stored_sums.get(when.timestamp())
            # Start writing at the first difference; every later sum depends on it.
            if statistics or previous is None or abs(previous - running) > 1e-6:
                statistics.append(StatisticData(start=when, state=cost, sum=running))

        if statistics:
            # Keep the series' own name ("... (meter 123456)"): writing statistics also
            # writes their metadata, and the regular pass names it after the register.
            names = await self._async_statistic_names()
            _, _, name_prefix = _build_statistic_ids(service_addr, "ELECTRIC")
            name = names.get(cost_id) or (names.get(main_id) or "").replace("consumption", "cost", 1)
            self._push_cost_statistics(
                cost_id, name or name_prefix.substitute(stat_type="cost"), statistics, "net billing", running
            )

    async def _async_cycle_total(self, statistic_id: str, forecast: Forecast) -> float | None:
        """
        Sum a statistic's hourly changes since the billing cycle started.

        The total is in the statistic's own unit, or ``None`` when it has no
        rows in this cycle.

        Rows imported earlier in this same poll are queued for the recorder and
        may not be saved yet, so the total can trail by one poll on top of the
        API's data delay.
        """
        cycle_start = dt_util.start_of_local_day(forecast.start_date)
        rows = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            cycle_start,
            None,
            {statistic_id},
            "hour",
            None,
            {"change"},
        )
        series = rows.get(statistic_id)
        if not series:
            return None
        return sum(row.get("change") or 0.0 for row in series)

    def _push_cost_statistics(
        self,
        cost_statistic_id: str,
        cost_stat_name: str,
        cost_statistics: list[StatisticData],
        operation_type: str,
        final_sum: float,
    ) -> None:
        """
        Build cost StatisticMetaData and submit rows to the HA recorder.

        Factored out to avoid code duplication between
        :meth:`_process_and_insert_statistics` (regular backfill/update) and
        :meth:`_async_recalculate_historic_costs_locked` (historic recalculation),
        which previously duplicated this block verbatim.

        Cost statistics use ``unit_class=None`` and
        ``unit_of_measurement=None`` because HA represents monetary values
        without a physical unit class in the statistics schema.

        Args:
            cost_statistic_id: Full HA statistic ID for the cost series.
            cost_stat_name:    Human-readable name for the series.
            cost_statistics:   Pre-built list of :class:`StatisticData` rows
                               (each with ``start``, ``state``, and ``sum``).
            operation_type:    Short label for log messages (``"backfill"``,
                               ``"update"``, or ``"recalculation"``).
            final_sum:         The running sum at the end of the batch, logged
                               for diagnostic purposes.

        """
        cost_metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=cost_stat_name,
            source=DOMAIN,
            statistic_id=cost_statistic_id,
            unit_class=None,
            unit_of_measurement=None,
        )
        _LOGGER.info(
            "Adding %d hourly cost statistics for %s (%s, sum=%.4f)",
            len(cost_statistics),
            cost_statistic_id,
            operation_type,
            final_sum,
        )
        async_add_external_statistics(self.hass, cost_metadata, cost_statistics)

    async def _discover_registers(self, account: str) -> list[RegisterReads]:
        """
        Discover how many physical meter registers an account has.

        This is a one-time operation, called only for accounts that have never
        been backfilled. It fetches a short window of register-level data
        solely to count distinct ``usage_point_id`` values — it does not
        process or insert any of that data.

        Why a network call is safe here: this code path is only reached when
        ``get_last_statistics`` returns empty *and* ``_backfill_initiated`` is
        False, meaning this is a genuinely brand-new install or a first-time
        account. Established installs never reach this code (see
        :meth:`_insert_statistics` for the guard logic).

        Args:
            account: Account type (``"ELECTRIC"`` or ``"GAS"``).

        Returns:
            A list of :class:`~dominionsc.models.register_reads.RegisterReads`
            objects, one per physical meter register. Returns an empty list on
            any API failure, causing the caller to fall back to the legacy
            single-statistic path (safe default).

        """
        today = date.today()
        end_date = today - timedelta(days=1)
        start_date = end_date - timedelta(days=LOOKBACK_DAYS)
        tz = await dt_util.async_get_time_zone(self.api.get_timezone())
        start = datetime.combine(start_date, datetime.min.time()).replace(tzinfo=tz)
        end = datetime.combine(end_date, datetime.min.time()).replace(tzinfo=tz)
        try:
            return await self.api.async_get_register_reads(account, start, end)
        except (CannotConnect, ApiException) as err:
            _LOGGER.debug(
                "Register discovery failed for %s, falling back to legacy path: %s",
                account,
                err,
            )
            return []

    async def _process_account(
        self,
        account: str,
        usage_point_id: str | None,
        consumption_statistic_id: str,
        cost_statistic_id: str | None,
        name_prefix: Template,
        last_changed_per_account: dict[str, datetime],
        forecast: Forecast,
    ) -> None:
        """
        Decide whether to backfill or incrementally update one statistic series.

        This method contains the backfill-vs-update decision logic in a single
        place so that both the sole-register (legacy) path and the multi-register
        (Phase 5) path in :meth:`_insert_statistics` share identical behavior.

        Decision tree:
        - No existing statistics in recorder AND backfill not yet started
          -> start backfill, mark ``_backfill_initiated[backfill_key] = True``.
        - No existing statistics AND backfill already started
          -> skip (wait for recorder to commit the in-flight data).
        - Existing statistics found
          -> clear the backfill flag and perform an incremental update.

        The ``backfill_key`` is ``"{account}:{usage_point_id}"`` for multi-register
        accounts so two registers of the same account type (both ``"ELECTRIC"``)
        each get their own independent tracking flag.

        Args:
            account:                    Account type (``"ELECTRIC"`` or ``"GAS"``).
            usage_point_id:             ESPI UsagePoint ID for this register, or
                                        ``None`` for the legacy merged path.
            consumption_statistic_id:   HA statistic ID for energy consumption.
            cost_statistic_id:          HA statistic ID for cost, or ``None``.
            name_prefix:                Template for human-readable stat names.
            last_changed_per_account:   Mutable dict updated with the timestamp
                                        of the most recent data interval processed.
            forecast:                   Current billing forecast (used for backfill
                                        start date and billing-cycle estimation).

        """
        # Nullify cost_statistic_id for accounts where no cost mode is active.
        if account == "ELECTRIC":
            cost_mode, _, _ = _resolve_cost_config(self.config_entry.options)
            if cost_mode == COST_MODE_NONE:
                cost_statistic_id = None
        elif account == "GAS":
            gas_cost_mode, _ = _resolve_gas_cost_config(self.config_entry.options)
            if gas_cost_mode == COST_MODE_NONE:
                cost_statistic_id = None
        else:
            cost_statistic_id = None

        _LOGGER.debug("Updating Statistics for %s", consumption_statistic_id)

        consumption_unit_class = EnergyConverter.UNIT_CLASS if account == "ELECTRIC" else VolumeConverter.UNIT_CLASS
        consumption_unit = UnitOfEnergy.WATT_HOUR if account == "ELECTRIC" else UnitOfVolume.CUBIC_FEET

        # Check if we have existing statistics
        last_stat = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics,
            self.hass,
            1,
            consumption_statistic_id,
            True,
            {"sum"},
        )

        consumption_exists = bool(last_stat.get(consumption_statistic_id))

        # Also check for cost statistics (for electric accounts)
        last_cost_stat = {}
        if cost_statistic_id:
            last_cost_stat = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics, self.hass, 1, cost_statistic_id, True, {"sum"}
            )

        # Backfill-initiated tracking key: widened for a specific register so
        # two registers under the same measurement type (e.g. grid + solar,
        # both "ELECTRIC") don't share one flag. Unchanged (bare account) for
        # the legacy/sole-register case.
        backfill_key = f"{account}:{usage_point_id}" if usage_point_id else account

        if not consumption_exists:
            # No statistics - perform initial backfill
            if self._backfill_initiated.get(backfill_key, False):
                # Backfill was already started, waiting for recorder to commit
                _LOGGER.debug(
                    "Backfill already initiated for %s, waiting for recorder to commit",
                    consumption_statistic_id,
                )
                return

            _LOGGER.info(
                "First statistics update for %s - backfilling since last billing cycle.",
                consumption_statistic_id,
            )
            self._backfill_initiated[backfill_key] = True

        dominionsc_metadata = DominionSCStatisticMetadata(
            account=account,
            consumption_id=consumption_statistic_id,
            cost_id=cost_statistic_id,
            name_prefix=name_prefix,
            unit_class=consumption_unit_class,
            unit=consumption_unit,
            usage_point_id=usage_point_id,
        )

        if not consumption_exists:
            await self._backfill_statistics(
                dominionsc_metadata,
                last_changed_per_account,
                forecast,
            )
        else:
            # Statistics exist - perform incremental update
            self._backfill_initiated[backfill_key] = False
            _LOGGER.debug(
                "Found existing statistics for %s, performing incremental update",
                consumption_statistic_id,
            )

            await self._update_statistics(
                dominionsc_metadata,
                last_stat,
                last_cost_stat,
                last_changed_per_account,
                forecast,
            )

    async def _insert_statistics(
        self,
        accounts: list[str],
        service_addr_account_no: str,
        forecast: Forecast,
    ) -> dict[str, datetime]:
        """
        Orchestrate statistics insertion for all accounts on a service address.

        This is the main entry point for the statistics pipeline. It iterates
        over all account types (ELECTRIC, GAS) and routes each one through
        either the legacy single-statistic path or the multi-register (Phase 5)
        path.

        Statistic-ID stability guarantee (critical for existing installs)
        -----------------------------------------------------------------
        An account that already has statistics in the recorder (the
        ``legacy_last_stat`` check) is processed via the ORIGINAL path with
        **no register-discovery network call**. This guarantees that established
        installs' statistic IDs never change regardless of what register
        discovery might find, and Energy Dashboard history is never orphaned.

        Register discovery (a network call) only happens **once per account**,
        only for accounts that have **never** been backfilled:
        - 0 or 1 registers found -> use legacy IDs (identical to pre-Phase-5).
        - 2+ registers found (net-metered solar) -> use per-register IDs.

        After the first backfill the recorder will have statistics under the
        chosen ID, the ``legacy_last_stat`` check will be truthy on the next
        poll, and discovery will never be called again.

        Args:
            accounts:               List of account type strings (e.g.
                                    ``["ELECTRIC", "GAS"]``).
            service_addr_account_no: Service address / account number from API.
            forecast:               Current billing forecast.

        Returns:
            Dict mapping account type -> timestamp of most recent interval
            processed. Sensor entities use this for the ``last_changed`` value.

        """
        last_changed_per_account: dict[str, datetime] = {}
        for account in accounts:
            legacy_consumption_id, legacy_cost_id, legacy_name_prefix = _build_statistic_ids(service_addr_account_no, account)

            legacy_last_stat = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics,
                self.hass,
                1,
                legacy_consumption_id,
                True,
                {"sum"},
            )

            if legacy_last_stat.get(legacy_consumption_id) or self._backfill_initiated.get(account, False):
                # Established install, or a legacy backfill already started
                # this cycle and we're waiting on the recorder to commit --
                # proceed exactly as pre-Phase-5, no discovery call.
                await self._process_account(
                    account=account,
                    usage_point_id=None,
                    consumption_statistic_id=legacy_consumption_id,
                    cost_statistic_id=legacy_cost_id,
                    name_prefix=legacy_name_prefix,
                    last_changed_per_account=last_changed_per_account,
                    forecast=forecast,
                )
                continue

            # No legacy statistic, no backfill in flight: this account has
            # never been backfilled. Discover registers once to decide the
            # statistic-id scheme going forward.
            registers = await self._discover_registers(account)

            if len(registers) <= 1:
                await self._process_account(
                    account=account,
                    usage_point_id=None,
                    consumption_statistic_id=legacy_consumption_id,
                    cost_statistic_id=legacy_cost_id,
                    name_prefix=legacy_name_prefix,
                    last_changed_per_account=last_changed_per_account,
                    forecast=forecast,
                )
            else:
                _LOGGER.info(
                    "Account %s has %d meter registers; tracking separately: %s",
                    account,
                    len(registers),
                    [r.usage_point_id for r in registers],
                )
                for register in registers:
                    consumption_statistic_id, cost_statistic_id, name_prefix = _build_register_statistic_ids(
                        service_addr_account_no,
                        account,
                        usage_point_id=register.usage_point_id,
                        is_sole_register=False,
                    )
                    await self._process_account(
                        account=account,
                        usage_point_id=register.usage_point_id,
                        consumption_statistic_id=consumption_statistic_id,
                        cost_statistic_id=cost_statistic_id,
                        name_prefix=name_prefix,
                        last_changed_per_account=last_changed_per_account,
                        forecast=forecast,
                    )

        return last_changed_per_account

    async def _backfill_statistics(
        self,
        metadata: DominionSCStatisticMetadata,
        last_changed_per_account: dict[str, datetime],
        forecast: Forecast,
    ) -> None:
        """
        Load historical statistics on first setup (initial backfill).

        Determines the fetch window based on the user's backfill preferences
        in ``config_entry.options``:

        - **No extended backfill** (default): fetch from the billing-cycle
          start date provided by the API forecast to yesterday.
        - **Extended backfill** (``CONF_EXTENDED_BACKFILL=True``): fetch from
          365 days ago to yesterday.
        - **Extended cost backfill** (``CONF_EXTENDED_COST_BACKFILL=True``,
          requires extended backfill): also calculate cost for the full 365-day
          window. Without this flag, cost is only calculated from the current
          billing-cycle start even when consumption goes further back.

        The ``cost_start_date`` parameter limits cost calculation without
        limiting consumption fetching — users can have full consumption history
        while only computing costs from the point where the current rate
        schedule applies.

        After determining the date range, delegates to
        :meth:`_process_and_insert_statistics` with ``consumption_sum=0.0``
        (starting from scratch) and ``last_stat_dt=None`` (no prior data).

        Args:
            metadata:                  Statistic metadata for this account/register.
            last_changed_per_account:  Mutable dict updated with the latest interval
                                       timestamp after insert.
            forecast:                  Current billing forecast. ``start_date`` is
                                       used as the non-extended backfill start and as
                                       the cost-start gate when only consumption is
                                       extended.

        """
        today = date.today()
        billing_cycle_start = forecast.start_date
        data_date = today - timedelta(days=1)  # Yesterday

        extended = self.config_entry.options.get(CONF_EXTENDED_BACKFILL, False)
        extended_cost = self.config_entry.options.get(CONF_EXTENDED_COST_BACKFILL, False)

        start_date = today - timedelta(days=EXTENDED_BACKFILL_DAYS) if extended else billing_cycle_start

        # When consumption is extended but cost is not, limit cost to the
        # current billing cycle.  When both are extended (or neither is),
        # cost_start_date is None which means no additional restriction.
        cost_start_date: date | None = None
        if extended and not extended_cost:
            cost_start_date = billing_cycle_start

        _LOGGER.debug(
            "Backfilling statistics from %s to %s (extended=%s, extended_cost=%s, billing_cycle_start=%s)",
            start_date,
            data_date,
            extended,
            extended_cost,
            billing_cycle_start,
        )

        # Call the common processing function with initial values
        await self._process_and_insert_statistics(
            metadata=metadata,
            start_date=start_date,
            data_date=data_date,
            consumption_sum=0.0,  # Start from 0 for backfill
            cost_sum=0.0,  # Start from 0 for backfill
            last_stat_dt=None,  # No previous stat for backfill
            last_changed_per_account=last_changed_per_account,
            forecast=forecast,
            cost_start_date=cost_start_date,
        )

    async def _update_statistics(
        self,
        metadata: DominionSCStatisticMetadata,
        last_stat: dict,
        last_cost_stat: dict,
        last_changed_per_account: dict[str, datetime],
        forecast: Forecast,
    ) -> None:
        """
        Incrementally update statistics since the last recorded data point.

        Called when statistics already exist in the recorder (regular 6-hour
        polls after the initial backfill). The strategy is:

        1. Determine the last recorded statistic's timestamp and running sum.
        2. Compute a "lookback window" that extends ``LOOKBACK_DAYS`` before
           yesterday. This catches late-arriving API data (intervals the API
           delivered a day or two after the fact).
        3. Query the recorder for all existing statistic rows in that window
           so we can skip already-recorded hours while still contributing their
           Wh to the cumulative counter for tier accuracy.
        4. If the window contains only fully-covered dates AND there are no new
           days since the last statistic, skip the API call entirely.
        5. Otherwise, fetch usage data from the API and delegate to
           :meth:`_process_and_insert_statistics`.

        The existing ``consumption_sum`` and ``cost_sum`` from the last
        recorder row are passed through so the new statistics rows continue the
        cumulative sum from where the recorder left off.

        Args:
            metadata:                 Statistic metadata for this account/register.
            last_stat:                ``get_last_statistics`` result dict keyed by
                                      ``metadata.consumption_id``.
            last_cost_stat:           ``get_last_statistics`` result for the cost
                                      statistic, or an empty dict if none exists.
            last_changed_per_account: Mutable dict updated with the latest interval
                                      timestamp.
            forecast:                 Current billing forecast. ``start_date`` is
                                      used to clamp the lookback window to data
                                      the API actually has.

        """
        try:
            # Get the last recorded statistic time and sum
            last_stat_data = last_stat[metadata.consumption_id][0]
            last_stat_start = last_stat_data["start"]
            consumption_sum = float(last_stat_data.get("sum") or 0)

            _LOGGER.debug(
                "Last statistic for %s: start=%s (type=%s), sum=%.3f",
                metadata.consumption_id,
                last_stat_start,
                type(last_stat_start).__name__,
                consumption_sum,
            )

            # Convert to datetime for comparison
            if isinstance(last_stat_start, (int, float)):
                last_stat_dt = datetime.fromtimestamp(last_stat_start, tz=dt_util.UTC)
            else:
                last_stat_dt = last_stat_start

            # Convert to local timezone for date comparison
            local_tz = dt_util.get_default_time_zone()
            last_stat_local = last_stat_dt.astimezone(local_tz)
            last_stat_date = last_stat_local.date()

        except (KeyError, IndexError, TypeError, ValueError) as err:
            _LOGGER.warning(
                "Error parsing last statistic for %s: %s (last_stat=%s)",
                metadata.consumption_id,
                err,
                last_stat,
            )
            return

        # Get the last cost sum (default to 0 if cost stats don't exist yet)
        cost_sum = 0.0
        if metadata.cost_id:
            try:
                cost_sum = float(last_cost_stat[metadata.cost_id][0].get("sum") or 0)
            except (KeyError, IndexError, TypeError, ValueError) as err:
                _LOGGER.debug(
                    "WARNING: Unable to get cost_sum: %s, %s, %s",
                    str(last_cost_stat),
                    metadata.cost_id,
                    err,
                )

        # Determine the date range to fetch
        today = date.today()
        data_date = today - timedelta(days=1)  # Yesterday is the most recent complete day

        _LOGGER.debug(
            "Date comparison: last_stat_date=%s, data_date=%s",
            last_stat_date,
            data_date,
        )

        # ── Determine the lookback window for gap detection ──────────────
        # Look back LOOKBACK_DAYS from yesterday to catch late-arriving data
        # from the API (e.g. a day that was skipped and reported later).
        oldest_available = forecast.start_date
        lookback_date = max(data_date - timedelta(days=LOOKBACK_DAYS), oldest_available)

        # The fetch window covers whichever is earlier: the day after the
        # last stat (for new data) or the lookback date (for gap filling).
        start_date = min(last_stat_date + timedelta(days=1), lookback_date)
        if start_date < oldest_available:
            _LOGGER.warning(
                "Statistics are very stale (last: %s). Limiting fetch to last billing cycle. Some historical data may be lost.",
                last_stat_date,
            )
            start_date = oldest_available

        # ── Query recorder for existing statistics in the window ─────────
        # We need this both to detect gaps and to pass to the processing
        # function so it can skip already-recorded hours.
        tz = await dt_util.async_get_time_zone(self.api.get_timezone())
        lookback_start_dt = datetime.combine(start_date, datetime.min.time()).replace(tzinfo=tz)
        lookback_end_dt = datetime.combine(data_date + timedelta(days=1), datetime.min.time()).replace(tzinfo=tz)

        existing_rows = (
            await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                lookback_start_dt,
                lookback_end_dt,
                {metadata.consumption_id},
                "hour",
                None,
                {"start"},
            )
        ).get(metadata.consumption_id, [])

        existing_hours: set[datetime] = set()
        for row in existing_rows:
            ts = row["start"]
            if isinstance(ts, (int, float)):
                existing_hours.add(datetime.fromtimestamp(ts, tz=dt_util.UTC))
            else:
                existing_hours.add(ts)

        # ── Check whether there is anything to fetch ─────────────────────
        # Build the set of dates we expect to have data for in the window.
        expected_dates: set[date] = set()
        d = start_date
        while d <= data_date:
            expected_dates.add(d)
            d += timedelta(days=1)

        # Dates already fully covered in the recorder (at least 1 hour present).
        covered_dates: set[date] = set()
        for h in existing_hours:
            local_h = h.astimezone(tz) if tz else h
            covered_dates.add(local_h.date())

        missing_dates = expected_dates - covered_dates
        has_new_days = last_stat_date < data_date

        if not has_new_days and not missing_dates:
            _LOGGER.debug(
                "Statistics up to date and no gaps found in lookback window (%s to %s, %d hours recorded)",
                start_date,
                data_date,
                len(existing_hours),
            )
            last_changed_per_account[metadata.account] = last_stat_dt
            return

        if missing_dates:
            _LOGGER.info(
                "Detected %d missing date(s) in lookback window: %s",
                len(missing_dates),
                sorted(missing_dates),
            )

        _LOGGER.info(
            "Fetching statistics update from %s to %s "
            "(lookback=%d days, existing_hours=%d, missing_dates=%d, "
            "consumption_sum=%.3f%s)",
            start_date,
            data_date,
            (data_date - start_date).days,
            len(existing_hours),
            len(missing_dates),
            consumption_sum,
            f", cost_sum={cost_sum:.3f}" if metadata.cost_id else "",
        )

        # Call the common processing function, passing existing hours
        # so it can skip already-recorded intervals.
        await self._process_and_insert_statistics(
            metadata=metadata,
            start_date=start_date,
            data_date=data_date,
            consumption_sum=consumption_sum,
            cost_sum=cost_sum,
            last_stat_dt=last_stat_dt,
            last_changed_per_account=last_changed_per_account,
            forecast=forecast,
            existing_hours=existing_hours,
        )

    def _aggregate_hourly_data(
        self,
        usage_reads: list,
        metadata: DominionSCStatisticMetadata,
        forecast: Forecast | None,
        start_date: date,
        is_electric: bool,
        cost_start_date: date | None = None,
        existing_hours: set[datetime] | None = None,
    ) -> tuple[dict[datetime, float], dict[datetime, float]]:
        """
        Resolve cost config and delegate to the pure aggregation function.

        This is a thin coordinator-method wrapper around the pure
        :func:`~.aggregation.aggregate_hourly_data` function. It exists so that:

        1. The pure function has no dependency on the coordinator or HA.
        2. Tests that call ``coordinator._aggregate_hourly_data(...)`` or patch
           it (e.g. to inject mock data) are unaffected by the module split.

        See :func:`~.aggregation.aggregate_hourly_data` for the full parameter
        and return-value documentation.

        Args:
            usage_reads:      Raw interval objects from the Dominion API.
            metadata:         Statistic metadata for this account/register.
            forecast:         Current billing forecast.
            start_date:       Earliest date of the fetch window.
            is_electric:      ``True`` for ELECTRIC accounts.
            cost_start_date:  Optional gate for cost calculation start date.
            existing_hours:   Hours already present in the recorder (update path).

        Returns:
            ``(hourly_consumption, hourly_cost)`` dicts keyed by hour start.

        """
        if is_electric:
            cost_mode_here, fixed_rate_here, rate_plan_here = _resolve_cost_config(self.config_entry.options)
        else:
            # Gas accounts: resolve gas cost config; there is no fixed-rate mode.
            cost_mode_here, rate_plan_here = _resolve_gas_cost_config(self.config_entry.options)
            fixed_rate_here = 0.0
        return aggregate_hourly_data(
            usage_reads=usage_reads,
            metadata=metadata,
            forecast=forecast,
            start_date=start_date,
            cost_mode=cost_mode_here,
            fixed_rate=fixed_rate_here,
            rate_plan=rate_plan_here,
            cost_start_date=cost_start_date,
            existing_hours=existing_hours,
        )

    async def _process_and_insert_statistics(
        self,
        metadata: DominionSCStatisticMetadata,
        start_date: date,
        data_date: date,
        consumption_sum: float,
        cost_sum: float,
        last_stat_dt: datetime | None,
        last_changed_per_account: dict[str, datetime],
        forecast: Forecast | None,
        cost_start_date: date | None = None,
        existing_hours: set[datetime] | None = None,
    ) -> None:
        """
        Fetch usage data from the API, aggregate it, and write to the recorder.

        This is the common implementation shared by both the backfill path and
        the incremental-update path. It:

        1. Converts date bounds to timezone-aware datetimes for the API call.
        2. Fetches usage reads — either flat (legacy/sole-register path via
           ``async_get_usage_reads``) or register-specific (multi-register path
           via ``async_get_register_reads``, filtered to this metadata's
           ``usage_point_id``).
        3. Aggregates raw intervals into hourly buckets using
           :meth:`_aggregate_hourly_data`. Days the API has no data for yet
           are absent from the feed rather than zero-filled, so every
           returned reading (including real zero-usage days) is kept.
        4. Builds cumulative ``StatisticData`` rows (each row's ``sum`` includes
           all preceding rows) and submits them to the HA recorder via
           ``async_add_external_statistics``.

        The caller passes ``consumption_sum`` and ``cost_sum`` from the last
        existing statistic row so that new rows continue the cumulative sum
        series seamlessly. For the backfill path both are ``0.0``.

        Args:
            metadata:                 Statistic metadata (IDs, units, name prefix).
            start_date:               First day of the API fetch window (inclusive).
            data_date:                Last day of the fetch window (inclusive;
                                      typically yesterday — today's data is incomplete).
            consumption_sum:          Running sum of Wh at the start of this batch.
                                      ``0.0`` for initial backfill.
            cost_sum:                 Running sum of USD at the start of this batch.
                                      ``0.0`` for initial backfill.
            last_stat_dt:             Datetime of the most recent existing statistic
                                      row, or ``None`` for initial backfill. Used to
                                      populate ``last_changed_per_account`` when there
                                      is nothing new to insert.
            last_changed_per_account: Mutable dict updated with the timestamp of the
                                      last interval processed this run.
            forecast:                 Current billing forecast. Required for tiered-rate
                                      billing-cycle estimation.
            cost_start_date:          If set, cost rows are only produced for intervals
                                      on or after this date (extended consumption but
                                      not extended cost backfill).
            existing_hours:           Set of hour-start datetimes already in the
                                      recorder. Skipped in output but still contribute
                                      to cumulative Wh for tier accuracy.

        """
        # Convert dates to datetimes for API call
        tz = await dt_util.async_get_time_zone(self.api.get_timezone())
        start = datetime.combine(start_date, datetime.min.time()).replace(tzinfo=tz)
        end = datetime.combine(data_date, datetime.min.time()).replace(tzinfo=tz)

        # Track the initial sum to determine if this is a backfill or update
        initial_sum = consumption_sum

        try:
            if metadata.usage_point_id is None:
                # Legacy / sole-register path: flat, merged usage reads --
                # unchanged from pre-Phase-5 behavior.
                _LOGGER.debug("API: async_get_usage_reads")
                usage_reads = await self.api.async_get_usage_reads(metadata.account, start, end)
            else:
                # Multi-register path: fetch grouped by register and select
                # only this metadata's register. A register with no data in
                # this window (e.g. newly discovered) yields an empty list
                # rather than an error.
                _LOGGER.debug(
                    "API: async_get_register_reads (register=%s)",
                    metadata.usage_point_id,
                )
                registers = await self.api.async_get_register_reads(metadata.account, start, end)
                matching_register = next(
                    (r for r in registers if r.usage_point_id == metadata.usage_point_id),
                    None,
                )
                usage_reads = matching_register.reads if matching_register else []
        except CannotConnect as err:
            _LOGGER.warning("Could not fetch statistics data: %s", err)
            return
        except ApiException as err:
            _LOGGER.warning("Could not fetch statistics data: %s", err)
            return

        if not usage_reads:
            _LOGGER.debug(
                "No interval data for statistics (requested %s to %s). API may not have data available yet.",
                start_date,
                data_date,
            )
            # Set last_changed to the last statistic time if we have one
            if last_stat_dt:
                last_changed_per_account[metadata.account] = last_stat_dt
            return

        _LOGGER.debug("Received %d intervals for statistics", len(usage_reads))

        # Aggregate intervals into hourly buckets for consumption and cost
        is_electric = metadata.account == "ELECTRIC"
        hourly_consumption, hourly_cost = self._aggregate_hourly_data(
            usage_reads=usage_reads,
            metadata=metadata,
            forecast=forecast,
            start_date=start_date,
            is_electric=is_electric,
            cost_start_date=cost_start_date,
            existing_hours=existing_hours,
        )

        # Build statistics with cumulative sums
        consumption_statistics: list[StatisticData] = []
        cost_statistics: list[StatisticData] = []

        for hour_start in sorted(hourly_consumption.keys()):
            consumption = hourly_consumption[hour_start]
            consumption_sum += consumption
            consumption_statistics.append(StatisticData(start=hour_start, state=consumption, sum=consumption_sum))

        if hourly_cost:
            for hour_start in sorted(hourly_cost.keys()):
                cost = hourly_cost[hour_start]
                if cost > 0:
                    cost_sum += cost
                    cost_statistics.append(StatisticData(start=hour_start, state=cost, sum=cost_sum))

        if not consumption_statistics:
            _LOGGER.debug(
                "No new statistics to insert for %s (all hours may already be recorded)",
                metadata.consumption_id,
            )
            if last_stat_dt:
                last_changed_per_account[metadata.account] = last_stat_dt
            return

        if existing_hours:
            _LOGGER.info(
                "Gap-fill: inserting %d newly-available hours for %s",
                len(consumption_statistics),
                metadata.consumption_id,
            )

        # Update last_changed with the latest interval time
        last_changed_per_account[metadata.account] = usage_reads[-1].end_time

        # Create metadata for consumption
        consumption_metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=metadata.name_prefix.substitute(stat_type="consumption"),
            source=DOMAIN,
            statistic_id=metadata.consumption_id,
            unit_class=metadata.unit_class,
            unit_of_measurement=metadata.unit,
        )

        operation_type = "backfill" if initial_sum == 0.0 else "update"
        _LOGGER.info(
            "Adding %d hourly statistics for %s (%s, sum=%.3f)",
            len(consumption_statistics),
            metadata.consumption_id,
            operation_type,
            consumption_sum,
        )
        async_add_external_statistics(self.hass, consumption_metadata, consumption_statistics)

        # Add cost statistics for accounts with a cost mode configured
        # (both electric and gas when a gas rate plan is selected).
        if metadata.cost_id and cost_statistics:
            self._push_cost_statistics(
                metadata.cost_id,
                metadata.name_prefix.substitute(stat_type="cost"),
                cost_statistics,
                operation_type,
                cost_sum,
            )

    async def async_recalculate_historic_costs(
        self,
        start_date: date,
        end_date: date,
        new_options: dict[str, Any],
    ) -> None:
        """
        Recalculate cost statistics for a historic date range under a new rate.

        Public entry point, called as an ``asyncio`` task by the options flow
        (non-blocking). Acquires :attr:`recalculation_lock` for the full
        duration so :meth:`~.options_flow.DominionSCOptionsFlow.async_step_init`
        can detect a running recalculation and block a second one from starting.

        The actual work is delegated to
        :meth:`_async_recalculate_historic_costs_locked`. Because this coroutine
        is handed to ``hass.async_create_task`` and never awaited by its caller
        (the options flow saves and returns immediately), nothing else will ever
        observe an exception raised in here -- it must be the last line of
        defense. A network error (e.g. the connection being torn down mid-request
        by an HA restart) would otherwise surface only as an "unhandled task
        exception" traceback in the log, with no indication to the user that
        their recalculation silently failed.

        Args:
            start_date:  First day of the recalculation window (inclusive).
            end_date:    Last day of the window (inclusive; must not be in future).
            new_options: The new options dict (from the options flow). The new
                         cost mode and rate are read from this, not from the
                         config entry (which may not have been saved yet).

        """
        async with self.recalculation_lock:
            try:
                await self._async_recalculate_historic_costs_locked(start_date, end_date, new_options)
            except (CannotConnect, ApiException, TimeoutError) as err:
                _LOGGER.error("Historic cost recalculation failed: %s", err)
                # ApiException carries the body that could not be parsed. Without
                # it the log says only "Failed to decode X", which does not
                # distinguish an API change from an HTML error/login page. The
                # body can contain session identifiers, so only its shape is
                # logged at error level; the content needs debug logging.
                body: str | None = getattr(err, "response_text", None)
                if body is not None:
                    _LOGGER.error(
                        "Unexpected response: %d chars, starts with %r",
                        len(body),
                        body.lstrip()[:40],
                    )
                    _LOGGER.debug("Full unexpected response body: %s", body[:2000])
                persistent_notification.async_create(
                    self.hass,
                    (
                        f"The historic cost recalculation for {start_date} to "
                        f"{end_date} failed: {err}\n\n"
                        "Go to **Settings → Devices & Services → Dominion Energy SC "
                        "→ Configure** to try again."
                    ),
                    title="Dominion Energy SC: Recalculation Failed",
                    notification_id="dominionsc_recalculation_failed",
                )

    async def _async_recalculate_historic_costs_locked(
        self,
        start_date: date,
        end_date: date,
        new_options: dict[str, Any],
    ) -> None:
        """
        Re-price stored consumption rows and upsert cost statistics.

        Called while :attr:`recalculation_lock` is held. Runs independently
        for each account type present on the service address:

        - **ELECTRIC**: recalculated when ``new_options[CONF_COST_MODE]`` is
          not ``COST_MODE_NONE``. Tiered modes (Rate 8, Rate 6) estimate
          billing-cycle boundaries so the cumulative Wh counter resets
          correctly at each cycle.
        - **GAS**: recalculated when ``new_options[CONF_GAS_COST_MODE]`` is
          not ``COST_MODE_NONE``. Gas rates (32S, 32V) are flat, so no
          billing-cycle tracking is needed.

        Both accounts share the same window-fetch / seed / price / upsert
        logic, delegated to :meth:`_recalculate_one_account`.

        Why both accounts need this (history): this originally only handled
        ELECTRIC, on the assumption gas had no cost statistic. That stopped
        being true once gas cost modes were added -- a user enabling a gas
        rate plan had no way to price consumption recorded before (or
        without) a priced cost, since the coordinator's regular incremental
        poll only prices *newly recorded* hours (see aggregation.py's
        ``existing_hours`` skip) and never revisits already-recorded ones.
        Recalculation is the only path that re-prices existing rows, so it
        has to cover gas too or gas cost silently stays $0.00 forever.

        Args:
            start_date:  First day of the recalculation window (inclusive).
            end_date:    Last day of the window (inclusive).
            new_options: Options dict containing the new electric cost mode/
                         rate and gas cost mode.

        """
        new_cost_mode, new_fixed_rate, rate_plan = _resolve_cost_config(new_options)
        new_gas_cost_mode, gas_rate_plan = _resolve_gas_cost_config(new_options)

        want_electric = new_cost_mode != COST_MODE_NONE
        want_gas = new_gas_cost_mode != COST_MODE_NONE

        if not want_electric and not want_gas:
            _LOGGER.info("New cost mode is NONE; skipping recalculation.")
            return

        _LOGGER.info(
            "Starting historic cost recalculation from %s to %s (electric mode: %s, gas mode: %s)",
            start_date,
            end_date,
            new_cost_mode if want_electric else "unchanged",
            new_gas_cost_mode if want_gas else "unchanged",
        )

        tz = await dt_util.async_get_time_zone(self.api.get_timezone())

        def _to_dt(d: date) -> datetime:
            """Convert a local calendar date to the recorder query timezone."""
            return datetime.combine(d, datetime.min.time()).replace(tzinfo=tz)

        window_start = _to_dt(start_date)
        window_end = _to_dt(end_date + timedelta(days=1))

        # The library annotates this as ``list[list[str] | str]``; it is really a
        # ``[accounts, service_addr]`` pair.
        accounts, live_service_addr = cast("tuple[list[str], str]", await self.api.async_get_accounts())
        canonical_addr = self.config_entry.data.get(CONF_SERVICE_ADDR) or live_service_addr

        if want_electric:
            if "ELECTRIC" not in accounts:
                _LOGGER.info("No ELECTRIC account found; nothing to recalculate.")
            else:
                billing_cycles: tuple[BillingCycle, ...] = ()
                if rate_plan is not None:
                    # Prefer the forecast the last poll already fetched. Only
                    # ``start_date``/``end_date`` are used here, to anchor the
                    # billing-cycle estimate, so a cached forecast is as good as
                    # a fresh one -- and re-fetching made an otherwise offline
                    # operation fail outright whenever that endpoint hiccuped
                    # (it returns HTML rather than JSON when the session token
                    # is stale, which is easy to provoke right after a backfill).
                    forecast = self.data.forecast if self.data else None
                    if forecast is None:
                        forecast = await self.api.async_get_forecast()
                    billing_cycles = estimate_billing_cycles(forecast, earliest=start_date, latest=end_date)
                await self._recalculate_one_account(
                    account="ELECTRIC",
                    canonical_addr=canonical_addr,
                    cost_mode=new_cost_mode,
                    fixed_rate=new_fixed_rate,
                    rate_plan=rate_plan,
                    billing_cycles=billing_cycles,
                    start_date=start_date,
                    end_date=end_date,
                    window_start=window_start,
                    window_end=window_end,
                    tz=tz,
                )
                if rate_plan is not None:
                    await self._async_apply_net_billing(canonical_addr, accounts, forecast, new_options, since=start_date)

        if want_gas:
            if "GAS" not in accounts:
                _LOGGER.info("No GAS account found; nothing to recalculate.")
            else:
                # Gas rates are always flat (no TieredUsageCharge) -- no
                # billing-cycle tracking needed, unlike tiered electric rates.
                await self._recalculate_one_account(
                    account="GAS",
                    canonical_addr=canonical_addr,
                    cost_mode=new_gas_cost_mode,
                    fixed_rate=0.0,
                    rate_plan=gas_rate_plan,
                    billing_cycles=(),
                    start_date=start_date,
                    end_date=end_date,
                    window_start=window_start,
                    window_end=window_end,
                    tz=tz,
                )

        _LOGGER.info("Historic cost recalculation complete.")

    async def _recalculate_one_account(
        self,
        account: str,
        canonical_addr: str,
        cost_mode: str,
        fixed_rate: float,
        rate_plan: RatePlan | None,
        billing_cycles: tuple[BillingCycle, ...],
        start_date: date,
        end_date: date,
        window_start: datetime,
        window_end: datetime,
        tz: Any,
    ) -> None:
        """
        Re-price one account's stored consumption rows and upsert its cost statistic.

        Shared implementation for both the ELECTRIC and GAS branches of
        :meth:`_async_recalculate_historic_costs_locked`. Works in four stages:

        1. **Fetch consumption rows** from the recorder. When ``billing_cycles``
           is non-empty, the fetch window extends back to the start of the
           earliest cycle (which may be before ``start_date``) so the
           cycle-to-date usage is seeded correctly for mid-cycle starts.
        2. **Seed the running cost sum** from the last cost statistic row that
           precedes the window, so the recalculated series stays continuous
           with any pre-existing rows outside the window.
        3. **Price each consumption row** with an
           :class:`~.cost.IntervalCostCalculator`, which resets cycle-to-date
           usage at ``billing_cycles`` boundaries. Only rows within the
           requested window are priced and emitted; earlier rows are only
           counted toward cycle-to-date usage.
        4. **Upsert** via :meth:`_push_cost_statistics`.

        Args:
            account:         ``"ELECTRIC"`` or ``"GAS"`` — used to build this
                             account's statistic IDs.
            canonical_addr:  Service address used to build statistic IDs.
            cost_mode:       ``COST_MODE_*`` to price this account's rows under.
            fixed_rate:      $/kWh for ``COST_MODE_FIXED``. Always ``0.0`` for
                             GAS, which has no fixed-rate mode of its own.
            rate_plan:       Library ``RatePlan`` for tiered/flat/TOU modes,
                             or ``None``.
            billing_cycles:  Estimated billing cycles for tier resets, or empty
                             when no rate plan is selected (fixed rate) or
                             for gas, whose plans have no tiers.
            start_date:      First day of the recalculation window (inclusive).
            end_date:        Last day of the window (inclusive).
            window_start:    ``start_date`` as a timezone-aware datetime.
            window_end:      The day after ``end_date`` as a timezone-aware
                             datetime (the recorder query is exclusive of
                             this bound).
            tz:              Timezone used to convert stored UTC timestamps to
                             local dates for billing-cycle lookup.

        """
        consumption_id, cost_id, name_prefix = _build_statistic_ids(canonical_addr, account)

        # Start from the earliest estimated cycle so cycle-to-date usage is
        # correct even when the window starts mid-cycle.
        fetch_start = window_start
        if billing_cycles:
            fetch_start = min(
                fetch_start,
                datetime.combine(billing_cycles[0].start, datetime.min.time()).replace(tzinfo=tz),
            )

        # No upper bound: every hour from the window start through the end of
        # recorded consumption is re-priced and re-summed. Stopping at
        # ``window_end`` would leave the rows after it carrying sums computed
        # against the old prices, i.e. a step discontinuity in a series whose
        # whole meaning is cumulative. ``window_end`` therefore bounds nothing
        # here; it is retained for the log messages below.
        consumption_rows = (
            await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                fetch_start,
                None,
                {consumption_id},
                "hour",
                None,
                {"state"},
            )
        ).get(consumption_id, [])

        if not consumption_rows:
            _LOGGER.warning("No %s consumption data in %s-%s.", account, start_date, end_date)
            return

        # ── Seed running cost sum from the last record before the window ──────
        # This must be the last cost row *preceding* window_start, not simply the
        # newest row overall. ``get_last_statistics`` returns the newest row, which
        # for any re-pricing of history falls inside (or after) the window — so
        # seeding from it silently fell back to 0.0 and restarted the cumulative
        # sum mid-series, leaving recalculated hours on a zero-based baseline while
        # untouched neighbours kept the original one. ``sum`` is cumulative across
        # the whole series, so a wrong seed corrupts every later delta.
        prior_cost_rows = (
            await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                dt_util.utc_from_timestamp(0),
                window_start,
                {cost_id},
                "hour",
                None,
                {"sum"},
            )
        ).get(cost_id, [])
        pre_cost_sum = float(prior_cost_rows[-1].get("sum") or 0.0) if prior_cost_rows else 0.0

        # ── Price each row; the calculator resets usage at cycle boundaries ───
        cost_statistics: list[StatisticData] = []
        running_sum = pre_cost_sum
        calculator = IntervalCostCalculator(cost_mode, fixed_rate, rate_plan, meter_unit_for(account), billing_cycles)

        for row in consumption_rows:
            hour_dt = datetime.fromtimestamp(row["start"], tz=dt_util.UTC)
            interval_usage = float(row.get("state") or 0.0)
            row_date = hour_dt.astimezone(tz).date() if tz else hour_dt.date()

            # Rows before the window were only fetched to seed cycle-to-date
            # usage for a mid-cycle start.
            if row_date < start_date:
                calculator.observe(hour_dt, interval_usage)
                continue

            cost = calculator.price(hour_dt, interval_usage)
            if cost > 0:
                running_sum += cost
                cost_statistics.append(StatisticData(start=hour_dt, state=cost, sum=running_sum))

        if not cost_statistics:
            _LOGGER.warning(
                "Recalculation produced no %s cost data for %s-%s.",
                account,
                start_date,
                end_date,
            )
            return

        self._push_cost_statistics(
            cost_id,
            name_prefix.substitute(stat_type="cost"),
            cost_statistics,
            "recalculation",
            running_sum,
        )
