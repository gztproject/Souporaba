# Input entities

The Energy Sharing integration **no longer requires Utility Meter helpers** or entities that expose `last_period` and `last_reset`.

Instead, it reads **cumulative energy counters** and creates aligned 15-minute settlement intervals internally on the **Prejemnik (Receiver)** Home Assistant instance.

## Terminology

| Slovenian | English | Role |
| Prejemnik | Receiver | Household that receives shared energy; hosts this integration |
| Oddajnik | Provider | Household that exports surplus energy for sharing |

## Overview table

| Input | Required | Meaning |
| Prejemnik (Receiver) total grid import | Yes | Cumulative energy imported by the receiver |
| Total received shared energy | Yes | Cumulative energy allocated to the receiver |
| Fixed allocation percentage | Conditional | Contractual share, including 0 to pause a month. Required when Oddajnik (Provider) export is not supplied |
| Oddajnik (Provider) total grid export | Conditional | Full cumulative exported surplus of the provider |
| Active load switches | Optional | One or more controllable switches used to absorb excess shared energy |
| Active load power sensors | Optional | Real-time power sensors paired with each active load switch (`W` or `kW`) |

**At least one** of fixed allocation percentage or provider total grid export must be configured.

Example entity IDs (placeholders — use your own sensor names):

| Role | Example entity ID |
| Prejemnik (Receiver) total grid import | `sensor.receiver_grid_import_total` |
| Total received shared energy | `sensor.receiver_shared_energy_total` |
| Oddajnik (Provider) total grid export | `sensor.provider_grid_export_total` |
| Fixed allocation percentage | `7.0` in the device Number entity or integration options |

Slovenian installations often use similar names, for example `sensor.prejemnik_skupni_prevzem` and `sensor.oddajnik_skupni_izvoz`.

## Operating modes

### A. Percentage-only mode

**Inputs:** receiver total import, shared energy total, fixed allocation percentage.

Oddajnik (Provider) interval export is **inferred**:

`inferred_provider_export = shared_interval / (fixed_percentage / 100)`

This value is labeled **inferred**, not directly measured.

At **0%** the integration does not infer export. Expected shared energy is 0 for that month.

### B. Export-only mode

**Inputs:** receiver total import, shared energy total, provider total export.

Settlement uses measured provider export deltas. The contractual percentage is not configured, but an **effective allocation percentage** can be calculated when provider export is greater than zero.

### C. Export + percentage mode (preferred)

**Inputs:** receiver total import, shared energy total, provider total export, fixed allocation percentage.

Provider export is the authoritative measured export. Expected shared energy is:

`expected_shared = provider_export_interval × fixed_percentage / 100`

The integration compares this with the actual shared-energy interval derived from the cumulative shared-energy counter. This mode supports the strongest reconciliation and diagnostics.

## Expected source properties

Each cumulative source should provide:

- a numeric, non-negative state;
- `unit_of_measurement` of `kWh` or `Wh`;
- normally monotonic increasing under normal operation.

The integration validates by semantics and unit, not only by metadata such as `device_class` or `state_class`.

Entities may be MQTT-mirrored from a remote Home Assistant instance (for example, Oddajnik counters on the Prejemnik instance). MQTT transport is outside this integration's responsibility.

## Internal 15-minute interval engine

The integration aligns intervals to wall-clock boundaries (`:00`, `:15`, `:30`, `:45` for 15-minute intervals).

At each boundary plus the configured processing delay:

1. Read cumulative source totals.
2. Compare them with persisted boundary snapshots.
3. Calculate interval deltas.
4. Calculate settlement values.
5. Persist snapshots and results atomically.

### First setup

The **first valid boundary establishes a baseline only**. No energy is added to integration-owned cumulative totals for that partial interval. Status: `initializing_baseline`.

### Counter resets

If a cumulative counter decreases, the integration treats this as a **counter reset or source replacement**:

- the affected interval is skipped;
- a new baseline is established from the current readings;
- integration-owned cumulative totals are **not** decreased.

### Skipped intervals and snapshots

Raw source snapshots **always advance** at every valid boundary read, even when settlement is skipped. This prevents a skipped interval from being merged into the next interval.

Reconciliation `skip_interval` mode skips accumulation of settlement totals but still advances raw snapshots.

### Limitations

Without a source-provided measurement timestamp on the cumulative entities, exact boundary attribution depends on how quickly the source entities update after each boundary. Optional timestamp attribute names can be configured in the options flow.

Missed historical intervals cannot always be reconstructed when only the latest cumulative reading is available.

## Active loads (optional)

Each configured active load is a pair:

- `switch_entity_id`
- `power_sensor_entity_id`
- `priority` (order in options)
- `enabled`

Global control option:

- `active_load_control_enabled` - when `false`, the integration keeps monitoring and learning measured power, but does not issue switch ON/OFF service calls.

Notes:

- Each finished settlement sets the **next** 15-minute ALC target from predicted leftover:
  `max(0, expected_shared − max(0, import − ALC_energy))`.
  Measured unused alone is not used as the sole budget, because a successful soak would otherwise zero the following slot.
- Switch ON state does not imply consumption. Control and learning are based on measured power.
- Learning uses integration-owned and manual/externally-turned-ON load periods.
- If a switch is ON but measured power remains below threshold after startup grace, load is treated as idle for the interval.
- Integration can reallocate remaining interval target to other configured loads.
- Integration only turns OFF loads it previously turned ON.
- You can run `energy_sharing.calibrate_loads` to sequentially sample configured loads and bootstrap `estimated_power_w` after setup or upgrades.

## Reconciliation (export + percentage mode)

Reconciliation passes when **either**:

- `abs(shared - expected_shared) <= allocation_tolerance_kwh`, **or**
- `allocation_difference_pct <= allocation_tolerance_pct`

Failure modes:

- **warn** — process using actual shared-energy delta and record a warning;
- **skip_interval** — do not add the interval to cumulative settlement totals.

## How often the counters should report

Settlement needs each counter to be current a few seconds after every 15-minute boundary. A counter that reports less often than that is read with its last value, so energy from the end of one interval is attributed to the next. Totals stay correct; the split between neighbouring intervals does not.

Active-load control with **Follow the counters during the interval** needs more:

| Counter | Needed | Better |
| --- | --- | --- |
| Prejemnik import | a report at least every 7.5 minutes | every 10–60 seconds (local reading of the meter port) |
| Shared energy or Oddajnik export | a report at least every 7.5 minutes while energy flows | every 10–60 seconds; reporting only on change is fine |
| Load power sensors | every 10 seconds | immediately on change (for Tasmota: `PowerDelta`) |

Slower feeds still work for settlement and for the fallback prediction; the controller reports `import_feed_too_slow` or `shared_feed_too_slow` in the `live_budget` attribute of the **Active load target** sensor.

## Optional timestamp attributes

For advanced setups, you may configure an attribute name that contains the source measurement timestamp, for example `meter_timestamp` or `reading_time`. These are optional and not required for initial setup.

## Changing sources

Prejemnik (Receiver) total import and shared energy total are identity settings in the config entry. Changing them requires removing and re-adding the integration, or using a dedicated reconfigure flow if available.

Oddajnik (Provider) export source, fixed percentage, timing, tolerances, timestamp attributes, and optional monthly production factors can be changed in the options flow. After major source changes, use **Reinitialize baseline** if needed.

## Monthly allocation and analysis export

Change the contractual % each month with the **Fixed allocation percentage** number on the integration device. That writes `fixed_allocation_percentage` in options immediately. Only Home Assistant administrators can change it; `number.set_value` calls from non-admin users are refused. **0%** pauses sharing for the month: expected shared energy is 0, reconciliation treats received shared energy against that zero, and active-load control does not soak surplus until you set a share above 0 again.

Use `energy_sharing.export_analysis_pack` to dump a selected period:

- `settlement_intervals.csv` — 15-minute Oddajnik export, Prejemnik import, shared energy, unused shared
- `energy.csv` — daily Oddajnik export and shared energy (export after sharing, YTD). Production and Oddajnik import are not inputs, so this is **not** a full EZ-1 net-metering reserve
- `active_loads.csv` — load energy, mop-up, and `idle_latched` (tank full) when the interval archive has snapshots
- `next_month_share.csv` — conservative (house load, ≤5% unused) and optimistic (ALC mop-up except full tanks, ≤15% unused) recommended % for the next Moj Elektro month, scaled by the statistical monthly production curve

The pack is written under the authenticated Media folder (`energy_sharing/`), not `/config/www`.

Optional Options fields `monthly_production_jan`…`dec` replace the built-in mid-Slovenia relative monthly PV factors. Absolute kWh or relative shares both work; only month-to-month ratios are used.

For regulatory background, eligibility, omrežnina vs energy billing, and the calibration workflow, see [REGULATORY_CONTEXT.md](REGULATORY_CONTEXT.md).
