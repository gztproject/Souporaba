<p align="center">
  <img src="graphics/banner.png" alt="Energy Sharing" width="640">
</p>

# Energy Sharing

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/integration)
[![Home Assistant](https://img.shields.io/badge/Home%20Assistant-2025.1.0+-41BDF5.svg?style=for-the-badge)](https://www.home-assistant.io/)
[![GitHub release](https://img.shields.io/github/v/release/gztproject/Souporaba?style=for-the-badge)](https://github.com/gztproject/Souporaba/releases)
[![License](https://img.shields.io/github/license/gztproject/Souporaba?style=for-the-badge)](LICENSE)

Home Assistant custom integration that calculates **solar energy sharing settlement** between an **Oddajnik (Provider)** and a **Prejemnik (Receiver)** using **cumulative energy counters** and an **internal 15-minute interval engine**.

The integration runs on the **Prejemnik (Receiver)** Home Assistant instance. It does **not** require Utility Meter helpers or `last_period` / `last_reset` attributes.

It is a **settlement monitor and calibration tool**, not a replacement for Moj Elektro registration or your supplier invoice. See [docs/REGULATORY_CONTEXT.md](docs/REGULATORY_CONTEXT.md).

## Intended use

### Phase 1 — Calibrate before official sharing

Start the integration **before** you register souporaba in Moj Elektro. Use measured Oddajnik (Provider) grid export and Prejemnik (Receiver) grid import in **export + percentage** mode (or export-only) to learn what allocation percentage actually fits your consumption pattern — instead of guessing (for example 7%).

Review interval and cumulative sensors (`ideal_share_last_interval`, `required_share_last_interval`, `effective_allocation_percentage_last_interval`, `unused_shared_last_interval`, `allocation_utilization_last_interval`) to pick an evidence-based percentage for your Moj Elektro registration.

### Phase 2 — Tune each month after go-live

Keep the integration running. Each month, compare registered sharing against real intervals and adjust the percentage for the **next** month in **Moj Elektro** (submit by the **10th** for effect on the **1st** of the following month). When you change the registered share, update the **Fixed allocation percentage** number on the device (or the same field in Options). Set that percentage to **0** to pause sharing for a month: expected shared energy becomes 0 and active-load control stops soaking surplus.

The integration **recommends and monitors**; you **register and confirm** sharing in Moj Elektro.

## What this integration does

1. Reads cumulative energy totals for receiver grid import and allocated shared energy.
2. Optionally reads cumulative provider grid export and/or a fixed contractual allocation percentage.
3. Creates aligned 15-minute intervals internally.
4. Calculates interval deltas from persisted boundary snapshots.
5. Computes settlement values, optional reconciliation, and integration-owned cumulative totals.
6. Optionally controls multiple active-load switches based on measured real-time power.

## Input entities

See [docs/INPUT_ENTITIES.md](docs/INPUT_ENTITIES.md) and [docs/REGULATORY_CONTEXT.md](docs/REGULATORY_CONTEXT.md).

| Input | Required | Meaning |
| Prejemnik (Receiver) total grid import | Yes | Cumulative energy imported by the receiver (`receiver_import_total_source`) |
| Total received shared energy | Yes | Cumulative energy allocated to the receiver (`shared_energy_total_source`) |
| Fixed allocation percentage | Conditional | Required when Oddajnik (Provider) export is not supplied |
| Oddajnik (Provider) total grid export | Conditional | Full cumulative exported surplus (`provider_export_total_source`) |

At least one of **fixed allocation percentage** or **provider total grid export** is required.

### Operating modes

- **Percentage-only** — infers provider export from shared energy and a non-zero fixed percentage. At 0% expected shared energy is 0 and export is not inferred.
- **Export-only** — uses measured provider export; effective percentage is derived
- **Export + percentage (preferred)** — measured export with reconciliation against shared energy

## First setup behavior

The first completed boundary after setup establishes a **baseline snapshot only**. No settlement energy is accumulated for the partial interval before that baseline.

## Installation

### HACS (recommended)

Requires [HACS](https://hacs.xyz/docs/setup/download) to be installed first.

1. Open **HACS** → **Integrations**
2. Open the **⋮** menu (top right) → **Custom repositories**
3. Add repository URL:

   `https://github.com/gztproject/Souporaba`

4. Category: **Integration** → **Add**
5. Search for **Energy Sharing** in HACS integrations and select **Download**
6. **Restart Home Assistant**
7. Go to **Settings → Devices & services → Add integration** and search for **Energy Sharing**

Track the `master` branch for stable releases. Tagged releases are published on [GitHub Releases](https://github.com/gztproject/Souporaba/releases).

### Manual

1. Copy `custom_components/energy_sharing` into `config/custom_components/`
2. Restart Home Assistant
3. Go to **Settings → Devices & services → Add integration** and search for **Energy Sharing**

Brand images live in `custom_components/energy_sharing/brand/` (`icon.png`, `logo.png`, and `@2x` variants). Home Assistant **2026.3+** serves them automatically. On older Home Assistant versions, the integrations UI may still show a generic placeholder until you upgrade.

## Configuration

1. **Settings → Devices & services → Add integration**
2. Search for **Energy Sharing**
3. Select:
   - Prejemnik (Receiver) total grid import cumulative sensor (e.g. `sensor.receiver_grid_import_total`)
   - Total received shared energy cumulative sensor (e.g. `sensor.receiver_shared_energy_total`)
   - Fixed allocation percentage and/or Oddajnik (Provider) total grid export (e.g. `sensor.provider_grid_export_total`)
4. In **Options**, configure optional **Active load switches**:
   - Enable/disable global active-load control (`active_load_control_enabled`)
   - Select one or more switch entities (e.g. boiler contactors)
   - Pair each switch with a real-time power sensor (`W` or `kW`)
   - Ordering defines priority
   - Each load can be enabled/disabled for manual override

## Moj Elektro link (optional)

The contractual share is registered in the Moj Elektro portal. With an API token in **Options → Moj Elektro API token**, the integration reads your registered sharing applications from the Moj Elektro API (`GET /souporaba`) and keeps the share in step by itself.

- The share in force is the one of the **confirmed** application (`POTRJENA`) whose dates include today. A change of share is a new application with its own dates, so it takes effect on its start date without anything to do here.
- When no confirmed application is in force, the share is **0**, which pauses sharing and active-load control.
- With **Take the allocation percentage from Moj Elektro** on (default), that share is written to the fixed allocation percentage. Switch it off to only show it.
- Read at start-up, when the token changes, and at 00:00, 06:00, 12:00 and 18:00. After a failed read it tries again every 10 minutes. Applications already known still end on their dates while the API cannot be reached.
- Two sensors appear once a token is saved: **Registered share (Moj Elektro)** and **Moj Elektro agreement** (confirmed / no agreement / several agreements / token not accepted / not reachable). Their attributes carry the application number, its dates, the days left, and the next application if one is confirmed or being processed.
- If several confirmed applications are in force at once (several Oddajnik, or several receiving metering points on one account), enter the metering point this integration follows in **Moj Elektro metering point**; its last digits are enough.
- The token is stored in the config entry like other Home Assistant credentials, is never shown in the form again, and is left out of diagnostics. **Remove the saved Moj Elektro token** forgets it.

The integration only reads. Applying for a share, changing it, and ending it still happen in Moj Elektro.

`scripts/moj_elektro_probe.py` prints what the API returns for your account without Home Assistant (see its header).

### Official 15-minute data

With a token saved, the integration also imports the shared energy Moj Elektro publishes per quarter hour for the sharing metering point (`GET /meter-readings`, register A−). This is the allocation the bill is based on. It arrives late, hours to days after the fact, so it is used for the record and never for switching loads.

- Each check (start-up, 00:00, 06:00, 12:00, 18:00) asks for every day that is not yet complete. A day counts as finished once all its quarter hours are there and it is three days old, so late data and later corrections are picked up. A day still incomplete after 45 days is no longer asked for.
- The first run brings in the whole history of every confirmed application inside the 14-month archive, at most 16 weekly requests per check; a longer history continues 10 minutes later.
- Each archived interval keeps its measured shared energy and gets the official value beside it. Nothing already recorded is overwritten, and the cumulative totals are not rewritten.
- The **share recommendation** uses the official figures where they exist: the Oddajnik export is worked back from the official allocation and the share registered for that day. Intervals in which the live feed was missing therefore still count.
- The **analysis pack** gains an `official_shared_kwh` column in `settlement_intervals.csv` and `energy.csv`.
- **Official data check** compares the two over the last seven days that have both: *matches*, *differs*, or *waiting* when there is nothing recent to compare. A day is out of line when it is off by more than 10 % and 0.1 kWh, the week when it is off by more than 5 %. Its attributes list the days, the totals, the official energy in intervals Home Assistant never settled, how far behind the data was when it arrived (`data_delay_hours`), and the comparison over the whole archive.
- **Shared energy difference from official** is that week's difference in percent, and **Newest official reading** is the time of the latest quarter hour published.
- When two confirmed applications overlap (two Oddajnik at once) nothing is imported until **Moj Elektro metering point** says which one this integration follows. An application that was ended early and replaced is recognised from its details.

What this does not replace: the live counters. Active-load control still needs the Oddajnik export (or the shared counter) and the Prejemnik import during the interval.

## Active load behavior

### Following the counters during the interval (default)

With **Follow the counters during the interval** switched on in Options, the controller does not wait for a finished interval to decide. Every 5 seconds it reads the Prejemnik import counter and the shared counter (or the Oddajnik export counter times the fixed percentage) and projects both to the end of the running interval:

```
leftover = shared at interval end − house import at interval end − energy the loads already took
```

- "House import" is the import with the controlled loads taken out, so a running boiler is not mistaken for a busier house.
- Each side is projected from its own last report, using its rate over the last few minutes. The two counters do not have to report at the same time.
- Each load is started **as late as it can still finish**. The leftover is nearly certain by then, so a kettle switched on mid-interval or a cloud over the Oddajnik cancels the run instead of turning it into grid consumption. When the leftover is more than a load can take in the time left, it starts at once and runs through.
- A load that is already running is switched off as soon as the leftover no longer covers it, and may pause and resume when there is time to spare.
- Both counters must report at least every 7.5 minutes (half an interval). A meter read every 6 minutes is enough; a faster one tightens the result. A feed that only reports changes is fine.
- If the import counter goes quiet, live tracking steps aside until it reports again. If the shared or export counter goes quiet, no further shared energy is counted, so a lost link cannot start loads.
- Whenever live tracking is not possible (feeds too slow, readings missing, option off), the controller falls back to the prediction below. The `Active load target` sensor shows which is in use in its `live_tracking_active` and `live_budget` attributes.
- Overshoot and undershoot of live-tracked intervals are booked from the controller's own counter readings at the exact boundaries, one interval later, so a slow meter does not distort them.

### Prediction from finished intervals (fallback)

- Each finished 15-minute settlement sets the **next** slot's ALC target.
- The target is **predicted leftover**, not only measured `unused_shared`:
  - house baseline import = `import − ALC energy` from the finished slot
  - last-interval leftover sample = `max(0, expected_shared − baseline)`
  - so a successful soak (unused ≈ 0) still schedules the next slot instead of skipping it
- With enough lit intervals (non-zero shared potential), ALC **linearly extrapolates** shared potential and organic import one slot ahead from a short rolling window (~1 hour), so morning ramp-up and afternoon decline are reflected in the next target instead of lagging by a full interval.
- Dark / zero-potential intervals are skipped so night zeros do not flatten the morning slope; with fewer than two lit samples the controller falls back to the last-interval formula.
- Correction from previous-slot tracking error is applied only outside a small energy deadband.
- Measured `unused_shared` from the finished slot is already gone to the supplier; ALC cannot reclaim it, only avoid repeating the miss.
- Control is driven by measured power/energy, not by switch ON state alone.
- When global active-load control is disabled, integration still monitors power and learns load behavior but performs no switch ON/OFF calls.
- Learning includes loads turned ON manually or by other automations (not only integration-owned starts).
- If a load is ON but measured power stays near zero (e.g. thermostat opened), the controller marks it idle for the interval and reallocates target energy to other loads.
- The integration only turns OFF switches it turned ON itself.
- User/manual ON loads are never auto-turned-off by the integration.
- Brief `unavailable`/`unknown` switch flickers do not count as manual overrides; ALC keeps ownership through device reconnect blips so it can still turn the load off.
- Optional predictive early-stop can turn owned loads off before scheduled runtime if measured interval energy is about to exceed target/deadband.
- Mopped-up / overshoot / undershoot tracking uses **ALC-owned** consumption only; energy from manual or other-automation ON periods still reduces remaining budget (so ALC does not stack on top) but does not count as ALC overshoot.
- Tracking error and correction credit non-owned consumption against the interval budget so external schedules do not inflate the next target.
- Leftover prediction uses **ALC-owned** interval energy, not all-load measured energy.
- ALC will not start a load when the leftover budget is below that load’s min-on energy (avoids guaranteed overshoot on tiny leftovers).
- **Active load total mopped-up energy** is a permanent sensor in **kWh** and is persisted across restarts/updates.
- An interval without shared energy, or a settlement that covers several missed intervals, clears the prediction history and sets the target to zero.
- A load that is running when the interval ends is left on for a few seconds until the next target arrives, so a long run is not cycled off and on at every boundary. If no target arrives it is switched off.

### Safety

- Switches the controller turned on are remembered across restarts. After a restart, a crash, or a reload, a load that is still on from the previous run is switched off.
- On Home Assistant shutdown, on unload, and when global active-load control is disabled, loads the controller turned on are switched off.
- A load that takes no power when switched on (thermostat satisfied) is left alone for 30 minutes, doubling up to 2 hours while it stays idle, instead of being clicked on every interval.
- The target, measured energy, correction, and the mopped-up / overshoot / undershoot totals record long-term statistics.

Example with two boilers:

- Boiler A ~2000 W, Boiler B ~1500 W
- Previous-interval predicted ALC target: 625 Wh
- Boiler A can receive up to ~500 Wh in 15 minutes
- Boiler B receives remaining ~125 Wh (~5 minutes)
- If Boiler A draws ~0 W because thermostat is satisfied, allocation is recalculated and shifted to Boiler B where possible.

Actual implementation always uses measured power values from sensors; these nominal values are illustrative only.

## Services

These actions are admin-only: a call made as a signed-in non-admin user is rejected, including a script that user starts. Calls with no user, such as triggered automations, still run. Every call must target the Energy Sharing device (`target: device_id: ...`); a call without one is rejected rather than applied to an arbitrary instance. Calibration switches loads on and off as the calling user, so that user also needs permission to control the configured switches.

- `energy_sharing.process_now` — process the latest eligible boundary
- `energy_sharing.reset_totals` — reset integration-owned cumulative totals (requires `confirm: true`)
- `energy_sharing.reinitialize_baseline` — record current source totals as a fresh baseline
- `energy_sharing.calibrate_loads` — sequentially sample active loads to establish starting power estimates
- `energy_sharing.export_analysis_pack` — write a period-selectable CSV pack (15-minute settlement, daily Oddajnik `energy.csv`, active loads if archived, and next-month conservative/optimistic share %) to **Media → Local → energy_sharing** (or `config/energy_sharing_exports` if Media is not configured). Files are not published on unauthenticated `/local/`.
- Device button: **Calibrate active loads** — available on the integration device page and triggers the same calibration flow
- Config number: **Fixed allocation percentage** — monthly Moj Elektro % without opening the full Options form

`recommended_share_conservative` and `recommended_share_optimistic` estimate the next month's % from archived 15-minute intervals and a statistical monthly production curve (built-in mid-Slovenia factors, optional 12-month override in Options). Submit the chosen % in Moj Elektro by the **10th**; the sensors only recommend.

## Migration from earlier versions

Versions that used 15-minute Utility Meter interval sources (`last_period` / `last_reset`) are **not compatible** with the cumulative-counter model. Config entries are migrated structurally, but you must verify and update source entities. Storage baselines and last-interval results are cleared; integration-owned cumulative totals are preserved where safe. Run **Reinitialize baseline** after reconfiguration.

## Development

### Branching

| Branch | Purpose |
| `master` | Stable releases only; each release is tagged (`vX.Y.Z`) |
| `dev` | Integration branch for ongoing work |
| `feature/*` | New features — branch from `dev`, merge back to `dev` |
| `bugfix/*` | Bug fixes — branch from `dev`, merge back to `dev` |
| `hotfix/*` | Urgent production fixes — branch from `master`, merge to `master` and `dev` |

**Day-to-day workflow**

1. Branch from `dev`: `git checkout dev && git pull && git checkout -b feature/my-change`
2. Open a PR into `dev` when ready.
3. For a release: merge `dev` → `master`, bump `custom_components/energy_sharing/manifest.json` version, tag, and create a GitHub Release.
4. Merge `master` back into `dev` so both branches stay aligned.

**Versioning (HACS)**

HACS reads the version from `manifest.json`. Bump that field for every release, then tag the commit (e.g. `v0.1.1`) and publish a GitHub Release.

### Local setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -q
ruff check custom_components tests
mypy custom_components
```

## License

MIT — see [LICENSE](LICENSE).
