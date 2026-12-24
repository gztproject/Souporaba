## Energy Sharing v0.4.0-beta.2 (pre-release)

Security hardening and a robustness fix on top of v0.4.0-beta.1.

### Security

- Energy Sharing actions (`process_now`, `reset_totals`, `reinitialize_baseline`, `calibrate_loads`, `export_analysis_pack`) are admin-only for signed-in users and require a device target; they no longer fall back to the first Energy Sharing instance. **Breaking:** add `target: device_id:` to any automation or script that calls them without one. Calls with no user, such as triggered automations, are not subject to the admin check.
- Calibration (action and device button) switches loads as the calling user, so Home Assistant checks that user's switch permissions.
- The **Fixed allocation percentage** number can be changed by administrators only. The Moj Elektro link still updates it.
- The diagnostics download no longer contains the config entry's unique id, the source and load entity ids, sensor states and attributes, the agreement number, or any energy, power and percentage value. Status codes, counters and dates are kept.

### Fixes

- A settlement result that is not a finite number is skipped (`skipped:non_finite_settlement`) instead of blocking every later interval.
- The allocation percentage must be 0 or from 0.01 through 100. A stored share below 0.01 is treated as 0 (paused).
- The required share, effective allocation and allocation difference percentages are reported only when their base is at least 1 Wh.
- Active-load power readings above 100 kW are ignored.

## Energy Sharing v0.4.0-beta.1 (pre-release)

Active-load control rework, the Moj Elektro link and official 15-minute data ahead of the 2027 season. Settlement arithmetic is unchanged.

This is a first beta: the reworked controller has run in tests and simulation only, and the official-data import has not yet run against the live Moj Elektro service from inside Home Assistant.

### New

- **Moj Elektro link** (Options, optional API token): reads the registered sharing applications and sets the allocation percentage to the share of the confirmed application in force today, 0 when none is. Adds the **Registered share (Moj Elektro)** and **Moj Elektro agreement** sensors. See README → Moj Elektro link.
- **Official 15-minute data from Moj Elektro** (with the same token): the shared energy published per quarter hour is imported into the archive beside the measured values, late data and corrections included. The share recommendation and the analysis pack use it, and three sensors report on it: **Official data check**, **Shared energy difference from official** and **Newest official reading**. See README → Official 15-minute data.
- **Follow the counters during the interval** (Options, on by default): the leftover shared energy is recalculated every 5 seconds from the import and shared / export counters and each load is started as late as it can still finish. Falls back to the prediction from finished intervals when the counters report too slowly or the option is off. See README → Active load behavior.
- Long-term statistics for the active-load target, measured energy, correction, tracking error, and the mopped-up / overshoot / undershoot totals.
- A load that takes no power when switched on is left alone for 30 minutes (doubling to 2 hours) instead of being retried every interval.

### Fixes

- Scheduling no longer fails at midnight with a processing delay of 60 seconds or more.
- Intervals keep their length and order across the daylight-saving changes.
- Adding the first active load through Options now starts control without a reload.
- A switch left on by a restart or crash is switched off on the next start; owned loads are switched off on shutdown and when control is disabled.
- A running load is no longer switched off and on again at every interval boundary.
- An interval without shared energy no longer leaves the previous target in place.
- A settlement that covers several missed intervals no longer inflates the next target.
- A switch that reports its new state while the service call is still running is no longer mistaken for a manual override.

### Notes

- The official data only adds to the archive. Measured interval values, the cumulative totals and the Energy dashboard statistics stay as they were recorded.
- The analysis pack has one more column at the end of `settlement_intervals.csv`, `energy.csv` and `next_month_share.csv`.
- For live-tracked intervals, overshoot is the load energy that was bought from the grid and undershoot is the shared energy left unused, both measured at the exact interval boundaries. Earlier versions measured both against the predicted target, so the totals are not comparable across the upgrade.

## Energy Sharing v0.3.0

Stable release after the 0.3.0 beta/RC soak. Cumulative-counter settlement, multi-load active-load control, the 15-minute analysis archive, and monthly allocation controls.

Set **Fixed allocation percentage** to **0** to pause sharing for a month (expected shared energy is 0; active-load control stops soaking surplus). Set it back above 0 when sharing starts again. Register the same 0% in Moj Elektro — this integration only monitors and controls locally.

### Since rc.3

- Allow a **0%** contractual allocation to pause a month without removing the percentage or the integration.

### Highlights

- Settlement from cumulative energy counters (no Utility Meter `last_period` / `last_reset`).
- Multi-load active-load control: ownership through unavailable flickers, owned vs all-load energy, min-start, linear leftover prediction, dark-interval skip.
- Rolling 14-month 15-minute archive and `energy_sharing.export_analysis_pack` under **Media → Local → energy_sharing**.
- Conservative / optimistic next-month share recommendations.
- Config number: **Fixed allocation percentage** (0–100, including 0 to pause).
- Home Assistant 2026.10 device actions (`ServiceCall` has no `.target`).

### Fixes carried from rc.2 / rc.3

- Retry apparent counter drops for `max_wait` instead of committing a reset on a 0-flash.
- If a reset was already committed and the old total comes back, skip that jump (do not accumulate it).
- Skip physically impossible interval jumps (above 100 kW continuous).
- Count missed intervals once (no extra +1 on the failure record).

A brief `0` flash on a mirrored shared-energy counter was treated as a real meter reset in rc.2; the restored total was then accumulated as energy (~411.6 kWh of fake shared / unused on the Trata soak). If you ran **rc.2 or earlier** through that soak and have not already reset, **reset integration totals** so those cumulatives start clean. Not required if you already reset on rc.3.

### After upgrade from rc.2 or earlier: reset totals

Required if you ran **rc.2** (or earlier) through the soak and did not reset on rc.3. The engine is already on the correct live snapshot; only the **integration-owned cumulatives** are poisoned (used / unused / shared / expected / import / export / billable, processed/skipped counters, ideal-share history, and ALC mopped/overshoot/undershoot).

This does **not** change Oddajnik/Prejemnik source meters. It does **not** reinitialize the baseline.

#### UI

1. Update to this release and **restart Home Assistant**.
2. Go to **Developer tools → Actions**.
3. Choose **Energy Sharing: Reset totals**.
4. Under **Targets**, select the Energy Sharing device (for example *Souporaba Trata*). Skip this if you have only one Energy Sharing instance.
5. Turn on **Confirm reset**.
6. **Perform action**.

You should see integration cumulative sensors return to `0`. The next completed 15-minute boundary will start accumulating again. Leave **Reinitialize baseline** alone unless you also want to drop the current partial interval.

#### YAML

```yaml
action: energy_sharing.reset_totals
data:
  confirm: true
target:
  device_id: YOUR_ENERGY_SHARING_DEVICE_ID
```

`confirm: true` is required. If the action fails with `confirmation_required`, the toggle/field was left off.

### Install

HACS or manual update, then **restart Home Assistant**. Track tagged releases on [GitHub Releases](https://github.com/gztproject/Souporaba/releases).
