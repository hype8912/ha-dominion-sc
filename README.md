# Home Assistant Integration for Dominion Energy SC

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/release/sctigercat1/ha-dominion-sc.svg)](https://github.com/sctigercat1/ha-dominion-sc/releases)
[![License](https://img.shields.io/github/license/sctigercat1/ha-dominion-sc.svg)](LICENSE)

A Home Assistant custom integration for Dominion Energy South Carolina customers to monitor their energy usage and billing information.

## Features

- **Hourly Interval Energy Usage Data**: Track your energy consumption with hourly granularity
- **Billing Information**: Monitor current billing cycle costs and forecasts
- **Energy Dashboard Compatibility**: Seamlessly integrate with Home Assistant's Energy Dashboard
- **Automatic Updates**: Data refreshes every 6 hours
- **Cost Estimation Options**:
  - South Carolina Rate Schedule 8 (Residential Service — tiered)
  - South Carolina Rate Schedule 6 (Energy Saver/Conservation — tiered)
  - South Carolina Rate Schedule 5 (Time of Use)
  - South Carolina Rate Schedule 7 (Time-of-Use Demand — energy portion only)
  - South Carolina Rate Schedule 2 (Low Use Residential Service — flat rate)
  - South Carolina Rate Schedule 1 (Good Cents Residential Service — tiered; closed to new customers)
  - South Carolina Rate Schedule 32S and 32V (Gas Standard / Gas Value)
  - Fixed rate pricing (custom $/kWh)
- **Multiple Energy Sources**: Support for both electric and gas services at the same service address

---

## Prerequisites

Before installing, verify the following:

### 1. Home Assistant version

This integration requires **Home Assistant 2026.10.0 or newer**. Check your version at **Settings** → **About**.

### 2. Two-factor authentication (TFA)

TFA is **supported but not required**. If your Dominion account has TFA enabled, the integration will prompt you to complete it during setup. If your account does not have TFA, setup proceeds directly after entering your credentials.

If you do have TFA enabled, **SMS (text message) verification is recommended** because it is the most reliable method with this integration.

### 3. Know your rate schedule

During setup you will be asked which rate schedule your account uses. To find yours:
- Check your most recent Dominion Energy bill — the rate schedule is printed in the rate/tariff section
- Log in to [dominionenergy.com](https://www.dominionenergy.com) → **My Account** → **My Bill** → look for "Rate Schedule"
- Call Dominion Energy SC customer service if you are unsure

If you don't know your rate, selecting **Rate 8** (Residential Service) is the most common choice for standard residential customers.

---

## Installation

### HACS (Recommended)

[HACS](https://hacs.xyz/) must be installed in your Home Assistant instance before proceeding.

1. Open HACS in your Home Assistant instance
2. Click the three dots (⋮) in the top-right corner
3. Select **Custom repositories**
4. In the **Repository** field enter: `https://github.com/sctigercat1/ha-dominion-sc`
5. Set **Category** to **Integration**
6. Click **Add**
7. Search for "Dominion Energy SC" in HACS and click **Download**
8. Restart Home Assistant

### Manual Installation

1. Download the latest release from the [releases page](https://github.com/sctigercat1/ha-dominion-sc/releases)
2. Extract the archive and copy the `custom_components/dominionsc` folder into your Home Assistant `config/custom_components/` directory:
   ```
   config/
   └── custom_components/
       └── dominionsc/       ← place folder here
           ├── __init__.py
           ├── manifest.json
           └── ...
   ```
3. Restart Home Assistant

---

## Configuration

### Initial Setup

1. Go to **Settings** → **Devices & Services**
2. Click **Add Integration**
3. Search for **Dominion Energy SC** and select it
4. Enter your Dominion Energy SC online account credentials:
   - **Username**: The email address or username you use to log in at dominionenergy.com
   - **Password**: Your dominionenergy.com account password
   - **Bidgely pilot ID (advanced)**: Leave at the default unless Dominion support tells you your account routes to a different Bidgely data pipeline
5. Complete two-factor authentication when prompted:
   - If your account has multiple TFA methods, you will be asked to choose one
   - Enter the code sent to you
6. Choose your **historical data backfill** preferences:
   - **Backfill extra consumption data** (default: off): Loads up to 365 days of historical electric and gas consumption. Off by default — only the current billing cycle is loaded.
   - **Backfill extra cost data** (default: off): Calculates estimated electric cost for the extended range. Requires consumption backfill to also be enabled. Cost accuracy decreases for older data because billing-cycle boundaries must be estimated.
   - > **Note**: You cannot enable extended backfill later without removing and re-adding the integration.
7. Choose your **electric cost tracking** preference:
   | Option | Description |
   |--------|-------------|
   | None | No cost calculation |
   | Rate 8 | Residential Service (tiered, most common) |
   | Rate 6 | Energy Saver/Conservation (tiered) |
   | Rate 5 | Time of Use (TOU) |
   | Rate 7 | Time-of-Use Demand (TOU energy portion only; demand charge not tracked) |
   | Rate 2 | Low Use Residential Service (flat rate; requires ≤ 400 kWh/month — verify eligibility with Dominion) |
   | Rate 1 | Good Cents Residential Service (tiered; closed to new customers — existing certified dwellings only) |
   | Fixed Rate | Enter a custom $/kWh rate |
8. If a **gas account** is detected on your service address, you will also be asked to choose a gas cost tracking preference:
   | Option | Description |
   |--------|-------------|
   | None | No gas cost calculation |
   | Rate 32S | Gas Standard Service |
   | Rate 32V | Gas Value Service |
9. Click **Submit**

### What to expect after setup

- **First data may take up to 24–48 hours to appear.** Dominion Energy SC reports interval data with a delay of 1–2 days. The integration will poll within minutes, but if Dominion has not yet published recent data, the Energy Dashboard will show no consumption until the next poll cycle (every 6 hours) when data becomes available.
- **The integration creates a device** named after your service address under **Settings** → **Devices & Services** → **Dominion Energy SC**.
- If you enabled extended backfill, the initial load of 365 days of data runs in the background and may take a few minutes to complete.

### Changing Cost Settings After Setup

Go to **Settings** → **Devices & Services** → **Dominion Energy SC** → **Configure**. When switching between rate schedules (electric) or enabling a gas rate plan, you will be offered the option to re-price your historical cost statistics with the new rate, over a date range you choose. Electric and gas are recalculated independently, so this works whether you're changing one, the other, or both at once.

The same screen also lets you change the **Bidgely pilot ID (advanced)**. Changing it reloads the integration.

The date-range picker defaults its start date to the earliest consumption data available for whatever you're recalculating, so accepting the default re-prices your full history. If you only want to re-price part of your history, adjust the start date.

### Configuration Parameters Reference

| Parameter | Description | Required | Default |
|-----------|-------------|----------|---------|
| Username | dominionenergy.com login email/username | Yes | — |
| Password | dominionenergy.com account password | Yes | — |
| Bidgely Pilot ID | Advanced: Bidgely data pipeline identifier; change only if Dominion support tells you to | No | Library default |
| Extended Backfill | Load up to 365 days of historical consumption | No | Off |
| Extended Cost Backfill | Calculate cost for the extended range | No | Off |
| Cost Mode | Electric cost calculation rate schedule | No | Rate 8 |
| Fixed Rate | Custom rate in $/kWh (only when Cost Mode = Fixed) | No | Current Rate 6 first-tier price |
| Gas Cost Mode | Gas cost calculation rate schedule | No | None |

---

## Sensors

All sensors are diagnostic entities and appear under the device created for your service address.

### Per-account sensors (one per energy source: Electric, Gas)

| Sensor | Description |
|--------|-------------|
| **{Account} latest data** | Timestamp of the most recent interval inserted into statistics (e.g. "Electric latest data"). Useful for checking data freshness. |

### Billing sensors (one set per service address)

These sensors are only created when Dominion's billing forecast is available for your account.

| Sensor | Description | Unit |
|--------|-------------|------|
| **Billing cost to date** | Dominion's reported spend in the current billing cycle | USD |
| **Billing forecasted cost** | Projected end-of-cycle spend | USD |
| **Billing typical monthly cost** | Historical average for comparison | USD |
| **Billing start date** | Billing cycle start (hidden by default) | date |
| **Billing end date** | Billing cycle end (hidden by default) | date |
| **Last Polling** | UTC timestamp of the most recent coordinator poll | timestamp |
| **Billing days remaining** | Whole days until the cycle's projected end date (0 on the last day). Updates just after local midnight | days |
| **Billing forecast vs last year** | Forecasted cost minus Dominion's figure for the same period last year; positive means a higher bill. Unavailable when Dominion has no prior-year figure | USD |
| **Billing data through** | Date through which Dominion's cost to date and usage run. It trails today by Dominion's data delay, which explains why cost to date lags. Disabled by default | date |

### Usage sensors

| Sensor | Description | Unit |
|--------|-------------|------|
| **Electric usage this billing cycle** | kWh recorded since the current cycle started, summed from the integration's consumption statistics. Created for every electric account regardless of rate plan. Lags the meter by Dominion's data delay. For multi-register (net-metered) accounts this is net usage (grid import minus solar export), so it can fall or be negative | kWh |
| **Gas usage this billing cycle** | Cubic feet recorded since the current cycle started, summed from the integration's consumption statistics. Created for every gas account. Same lag as the electric sensor. Disabled by default | ft³ |

> **Note:** Each total is read back right after each poll sends its new data to the recorder, which may not have saved that data yet. These sensors can therefore trail by one more 6-hour poll on top of Dominion's data delay. The gas cost sensor and the electric rate tier work the same way.

> **Warning:** Don't add these sensors to the Energy dashboard. The integration already imports electric and gas consumption there, so adding these sensors as well counts your usage twice.

### Gas cost sensor

| Sensor | Description | Unit |
|--------|-------------|------|
| **Gas cost this billing cycle** | Estimated gas cost since the current cycle started, summed from the integration's gas cost statistic. Resets each billing cycle (only created when Rate 32S or 32V is selected) | USD |

### Current rate sensors

Created when a rate plan (or Fixed Rate) is selected; not created for "None".

| Sensor | Description | Unit |
|--------|-------------|------|
| **Electric current rate** | Price per kWh in effect now for your selected plan. Re-evaluated every minute, so time-of-use periods and the May–September season change are picked up between polls. Attributes show the plan, season, and tier or TOU period. | USD/kWh |
| **Gas current rate** | Price per therm for your selected gas plan | USD/therm |
| **Electric current rate period** | Time-of-use period in effect now: `on_peak`, `off_peak` or `super_off_peak`. Created only for Rates 5 and 7, and changes at the period boundary rather than at the next poll. The `price` attribute is the rate in force | enum |
| **Electric current usage tier** | Usage tier in force now (for example `First 800 kWh`). Created only for Rates 1, 6 and 8. Attributes give `tier_upper_bound`, `cycle_usage` and `kwh_to_next_tier`. Disabled by default | text |

For tiered plans (Rates 1, 6, 8) the tier comes from this billing cycle's consumption statistics, which lag the meter by Dominion's data delay. If no statistics exist yet, the first tier is shown and the `tier_usage_known` attribute is `false`. Multi-register (net-metered) accounts use net usage (import minus export). Fixed charges are not included in the rate.

---

## Energy Dashboard Setup

The integration writes long-term statistics directly to the HA recorder. These appear in the **Energy Dashboard** under **Settings** → **Dashboards** → **Energy**.

### Statistic IDs

Statistics are named using your service address. The format is:

```
dominionsc:<service_address>_electric_energy_consumption
dominionsc:<service_address>_electric_energy_cost
dominionsc:<service_address>_gas_energy_consumption
dominionsc:<service_address>_gas_energy_cost
```

where `<service_address>` is your service address/account number with spaces and special characters replaced by underscores and lowercased. For example, service address `"12345 Main St"` becomes `12345_main_st`.

To find the exact ID in use: go to **Developer Tools** → **Statistics** and search for `dominionsc`.

### Adding statistics to the Energy Dashboard

1. Go to **Settings** → **Dashboards** → **Energy**
2. Under **Electricity grid**, click **Add consumption**
3. Search for `dominionsc` or your service address
4. Select the `..._electric_energy_consumption` statistic
5. For cost tracking, select **Use an entity tracking the total costs** and choose `..._electric_energy_cost`
6. For gas (if applicable), scroll to **Gas consumption**, click **Add gas source**, and select `..._gas_energy_consumption`
7. For gas cost tracking, select **Use an entity tracking the total costs** and choose `..._gas_energy_cost`

> **Pick the statistic, not the sensor.** Searching for "gas" (or "electric") in the cost picker also lists the integration's **Gas cost this billing cycle** and **Billing cost to date** sensors, because Home Assistant offers every monetary total as a candidate. Those are diagnostic running totals for the current billing cycle, not per-hour cost, and choosing one makes the Energy Dashboard show **$0.00** or wrong costs.
>
> Tell them apart by the subtitle in the picker: the statistics you want are labelled **Dominion Energy SC**, while the sensors are labelled with your service address.

| Statistic | Description | Unit |
|-----------|-------------|------|
| `dominionsc:<addr>_electric_energy_consumption` | Hourly electric consumption | Wh |
| `dominionsc:<addr>_electric_energy_cost` | Hourly electric cost (when a rate is selected) | USD |
| `dominionsc:<addr>_gas_energy_consumption` | Hourly gas consumption | ft³ |
| `dominionsc:<addr>_gas_energy_cost` | Hourly gas cost (when Rate 32S or 32V is selected) | USD |

---

## Example Automations

### Alert when forecasted bill exceeds a threshold

```yaml
automation:
  - alias: "High Energy Cost Alert"
    trigger:
      - platform: numeric_state
        entity_id: sensor.dominion_energy_sc_billing_forecasted_cost
        above: 150
    action:
      - service: notify.mobile_app
        data:
          message: "Your forecasted energy bill is ${{ states('sensor.dominion_energy_sc_billing_forecasted_cost') }}"
```

---

## Troubleshooting

### No data in the Energy Dashboard after setup

This is normal on first install. Dominion reports data with a 24–48 hour delay.

1. Wait at least 24 hours after setup, then manually trigger a refresh: **Settings** → **Devices & Services** → **Dominion Energy SC** → click the three dots → **Reload**
2. Check that the **{Account} latest data** sensor has a timestamp. If it reads "unavailable", Dominion has not yet published data for the current period.
3. Check Home Assistant logs (**Settings** → **System** → **Logs**) and search for `dominionsc` — the coordinator logs how many statistics rows it inserted on each poll.

### Authentication errors

1. Verify your credentials at [dominionenergy.com](https://www.dominionenergy.com)
2. Confirm TFA is enabled and working on your Dominion account (see [Prerequisites](#prerequisites))
3. If you recently changed your password, remove and re-add the integration
4. If you see a re-authentication prompt in HA, click it and re-enter your credentials — TFA session tokens expire periodically

### "Integration already configured" error

Each Dominion Energy SC account can only be added once. If you need to reconfigure, go to **Settings** → **Devices & Services** → **Dominion Energy SC** → click the three dots → **Delete**, then re-add.

### Cost statistics show $0 for historical data

Every schedule carries all the tariff periods the library records, and each interval is priced with the period that was in effect on its own date, so a rate change part-way through your history is handled automatically. The table below lists the earliest recorded period per schedule. Cost shows $0.00 for any interval before that date (for example, before 2025-07-23 for Rate 8, or before 2025-09-01 for either gas rate). This is expected, and it only affects extended backfill or recalculated history.

When an update adds rates for dates that previously had none, the integration posts a one-time notification prompting you to run **Recalculate History** so that stored $0.00 costs are re-priced.

### Energy Dashboard shows $0.00 cost while consumption looks right

The cost source is pointing at the wrong thing. In **Settings** → **Dashboards** → **Energy**, edit the source and confirm its cost is set to the `..._electric_energy_cost` / `..._gas_energy_cost` statistic (subtitle **Dominion Energy SC**) rather than one of the integration's cost *sensors*, which the picker lists alongside them. See [Adding statistics to the Energy Dashboard](#adding-statistics-to-the-energy-dashboard).

Home Assistant does not warn when a dashboard references a statistic that has no data — it simply renders $0.00 — so this looks like a calculation failure when it is a wiring problem.

### Energy Dashboard shows gaps or missing history

If you see a gap that starts on a specific date, your account's data was not available from the Dominion API for that period. The integration will automatically fill in late-arriving data on the next poll cycle (every 6 hours).

---

## Known Limitations

- **Data Delay**: Energy usage data is reported by Dominion Energy SC with a 24–48 hour delay. Real-time monitoring is not available.
- **Single Service Address**: Only one service address per Dominion Energy SC account is supported. Multiple service addresses may be added in a future release.
- **Solar / Net Metering**: If your electric account has two meter registers (grid delivery and solar export), each register is recorded as its own statistic with the last six digits of the meter ID in its name. Dominion does not reliably report which register is import and which is export, so you must identify them yourself when adding them to the Energy Dashboard. Registers are detected only when the account is first set up.
- **Cost Estimates**: Calculations are estimates based on the selected rate schedule. Actual bills may differ, particularly for historical data where billing-cycle boundaries must be estimated.
- **Gas Heat Content**: Gas is billed in therms but metered in cubic feet. Costs convert at 1.038 therms per 100 ft³ (the average BTU factor on one account's 2026 bills); your bill uses the heat content measured for your billing period, which varies slightly month to month.
- **Fixed Charges Not Included**: Daily and monthly fixed charges (Basic Facilities Charge, DER Program charge) are not included in cost statistics. Only energy usage charges are calculated, except for solar accounts on a time-of-use plan (below).
- **Solar cost on time-of-use plans**: Import and export are netted within each time-of-use period over the billing cycle, and fixed charges are included. The net cost is stored on the import register's cost statistic only (hours can be negative), so attach that one to grid consumption and add no compensation for the return register. Surplus export carries over before July 2026 and is credited at $0.03511/kWh from then; both rules are inferred from bills. Billing-cycle dates before the current cycle are estimates.
- **Rate 7 Demand Charge**: For Rate 7 (Time-of-Use Demand), only the time-of-use energy portion is tracked. The monthly on-peak billing demand charge cannot be determined from interval data.
- **TFA**: If your Dominion account has two-factor authentication enabled, you will be prompted to complete it during setup and periodically when the session token expires.

### Supported Rate Schedules

| Rate | Description | Type | Priced From |
|------|-------------|------|----------------|
| Rate 1 | Good Cents Residential Service | Tiered electric (closed to new customers) | 2025-07-23 |
| Rate 2 | Low Use Residential Service | Flat electric | 2025-07-23 |
| Rate 5 | Time of Use | TOU electric | 2024-09-01 |
| Rate 6 | Energy Saver/Conservation | Tiered electric | 2025-07-23 |
| Rate 7 | Time-of-Use Demand | TOU electric (energy only; demand charge not tracked) | 2025-07-23 |
| Rate 8 | Residential Service | Tiered electric | 2025-07-23 |
| Rate 32S | Gas Standard Service | Flat gas | 2025-09-01 |
| Rate 32V | Gas Value Service | Flat gas | 2025-09-01 |
| Fixed Rate | Custom $/kWh | Flat electric | n/a |

---

## Removal

Go to **Settings** → **Devices & Services** → **Dominion Energy SC** → click the three dots → **Delete**.

Removing the integration does not delete the long-term statistics already stored in the HA recorder. Your Energy Dashboard history is preserved. If you re-add the integration, it will resume writing to the same statistic IDs.

---

## Support

- [Open an issue](https://github.com/sctigercat1/ha-dominion-sc/issues)
- [dominion-sc-power library](https://github.com/sctigercat1/dominion-sc-power)

## Contributing

Contributions are welcome! Please submit a pull request with your proposed changes.

### Development Environment Setup

```bash
git clone https://github.com/sctigercat1/ha-dominion-sc.git
cd ha-dominion-sc

# Install uv if not already installed
curl -LsSf https://astral.sh/uv/install.sh | sh

uv sync
uv run pytest
uv run ruff check custom_components/ tests/
```

See [docs/DEVELOPER.md](docs/DEVELOPER.md) for full developer documentation.

## Credits

This project was inspired by [Opower](https://www.home-assistant.io/integrations/opower/), [ha-dominion-energy](https://github.com/YeomansIII/ha-dominion-energy), [ha-unraid](https://github.com/ruaan-deysel/ha-unraid), and [integration_blueprint](https://github.com/ludeeus/integration_blueprint). Much appreciated!

Special thanks to the Home Assistant and HACS communities.

## License

This project is licensed under the Apache License 2.0 — see the [LICENSE](LICENSE) file for details.

## Disclaimer

This is an unofficial integration and is not affiliated with, endorsed by, or connected to Dominion Energy SC. Use at your own risk. The authors are not responsible for any issues that may arise from using this integration.

## Privacy

This integration communicates directly with Dominion Energy SC's servers using your credentials. No data is sent to third parties. Your credentials are stored securely in Home Assistant's configuration and are only used to authenticate with Dominion Energy SC.
