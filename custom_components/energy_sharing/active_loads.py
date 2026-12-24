"""Runtime control for active load switches driven by measured power."""
# ruff: noqa: E501, SIM103

from __future__ import annotations

import asyncio
import bisect
import logging
import math
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from homeassistant.const import UnitOfPower
from homeassistant.core import CALLBACK_TYPE, Context, HomeAssistant, callback
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import (
    ACTIVE_LOAD_HANDOVER_GRACE_SECONDS,
    ACTIVE_LOAD_IDLE_BACKOFF_INITIAL_SECONDS,
    ACTIVE_LOAD_IDLE_BACKOFF_MAX_SECONDS,
    ACTIVE_LOAD_LATE_START_LEAD_SECONDS,
    ACTIVE_LOAD_LATE_START_PAUSE_SLACK_SECONDS,
    ACTIVE_LOAD_LIVE_HISTORY_SECONDS,
    ACTIVE_LOAD_LIVE_MAX_AGE_FRACTION,
    ACTIVE_LOAD_LIVE_MAX_GAP_FRACTION,
    ACTIVE_LOAD_LIVE_MIN_RATE_SPAN_SECONDS,
    ACTIVE_LOAD_LIVE_RATE_WINDOW_SECONDS,
    ACTIVE_LOAD_PREDICTION_HISTORY_SIZE,
    ACTIVE_LOAD_PREDICTION_MIN_STEP_KWH,
    CONF_ACTIVE_LOAD_CONTROL_ENABLED,
    CONF_ACTIVE_LOAD_CONTROL_TICK_SECONDS,
    CONF_ACTIVE_LOAD_CORRECTION_GAIN,
    CONF_ACTIVE_LOAD_ENERGY_DEADBAND_WH,
    CONF_ACTIVE_LOAD_IDLE_DETECTION_SECONDS,
    CONF_ACTIVE_LOAD_LIVE_MAX_SILENCE_SECONDS,
    CONF_ACTIVE_LOAD_LIVE_TRACKING,
    CONF_ACTIVE_LOAD_MAX_CORRECTION_WH,
    CONF_ACTIVE_LOAD_MIN_ACTIVE_POWER_W,
    CONF_ACTIVE_LOAD_MIN_OFF_SECONDS,
    CONF_ACTIVE_LOAD_MIN_ON_SECONDS,
    CONF_ACTIVE_LOAD_PREDICTIVE_EARLY_STOP,
    CONF_ACTIVE_LOAD_PREDICTIVE_MARGIN_WH,
    CONF_ACTIVE_LOAD_STARTUP_GRACE_SECONDS,
    DEFAULT_ACTIVE_LOAD_CONTROL_ENABLED,
    DEFAULT_ACTIVE_LOAD_CONTROL_TICK_SECONDS,
    DEFAULT_ACTIVE_LOAD_CORRECTION_GAIN,
    DEFAULT_ACTIVE_LOAD_ENERGY_DEADBAND_WH,
    DEFAULT_ACTIVE_LOAD_IDLE_DETECTION_SECONDS,
    DEFAULT_ACTIVE_LOAD_LIVE_MAX_SILENCE_SECONDS,
    DEFAULT_ACTIVE_LOAD_LIVE_TRACKING,
    DEFAULT_ACTIVE_LOAD_MAX_CORRECTION_WH,
    DEFAULT_ACTIVE_LOAD_MIN_ACTIVE_POWER_W,
    DEFAULT_ACTIVE_LOAD_MIN_OFF_SECONDS,
    DEFAULT_ACTIVE_LOAD_MIN_ON_SECONDS,
    DEFAULT_ACTIVE_LOAD_PREDICTIVE_EARLY_STOP,
    DEFAULT_ACTIVE_LOAD_PREDICTIVE_MARGIN_WH,
    DEFAULT_ACTIVE_LOAD_STARTUP_GRACE_SECONDS,
    DEFAULT_MAX_PLAUSIBLE_INTERVAL_POWER_W,
    DEFAULT_PROCESSING_DELAY,
)
from .helpers import (
    get_current_interval,
    interval_id_from_boundaries,
    parse_finite_number,
    read_cumulative_source,
)

_LOGGER = logging.getLogger(__name__)


def parse_power_watts(raw_value: str, unit: str | None) -> float | None:
    """Parse sensor power and normalize to watts."""
    value = parse_finite_number(raw_value)
    if value is None or value < 0:
        return None
    if unit == UnitOfPower.KILO_WATT:
        watts = value * 1000.0
    elif unit == UnitOfPower.WATT:
        watts = value
    elif unit in ("kW", "W"):
        watts = value * 1000.0 if unit == "kW" else value
    else:
        return None
    # Power is integrated into interval energy and learned estimates; an
    # implausible reading could overflow them to a value storage rejects.
    if watts > DEFAULT_MAX_PLAUSIBLE_INTERVAL_POWER_W:
        return None
    return watts


@dataclass(slots=True)
class ActiveLoadConfig:
    """Static active load configuration."""

    switch_entity_id: str
    power_sensor_entity_id: str
    priority: int
    enabled: bool = True


@dataclass(slots=True)
class ActiveLoadRuntime:
    """Per-load runtime state for one integration entry."""

    config: ActiveLoadConfig
    switch_is_on: bool = False
    switch_available: bool = False
    measured_power_w: float = 0.0
    estimated_power_w: float | None = None
    owns_switch: bool = False
    accepting_power: bool = False
    startup_probing: bool = False
    idle_latched_until_interval_id: str | None = None
    manually_excluded_until_interval_id: str | None = None
    last_start_ts: datetime | None = None
    last_stop_ts: datetime | None = None
    below_threshold_since: datetime | None = None
    interval_energy_wh: float = 0.0
    allocated_target_wh: float = 0.0
    scheduled_runtime_s: float = 0.0
    skip_reason: str | None = None
    pending_stop_after_min_on: bool = False
    last_integration_context_id: str | None = None
    # Set when the load took no power: it is skipped until this moment.
    idle_backoff_until: datetime | None = None
    idle_backoff_seconds: float = 0.0


@dataclass(slots=True)
class ActiveLoadIntervalState:
    """Interval-level target and tracking state."""

    interval_id: str | None = None
    interval_end: datetime | None = None
    interval_target_wh: float = 0.0
    previous_target_wh: float = 0.0
    previous_actual_wh: float = 0.0
    previous_measured_total_wh: float = 0.0
    previous_tracking_error_wh: float = 0.0
    correction_wh: float = 0.0
    measured_total_wh: float = 0.0
    owned_measured_total_wh: float = 0.0
    interval_start: datetime | None = None
    # The interval that ended last: settlement asks about it after the roll.
    previous_interval_id: str | None = None
    previous_live_tracked: bool = False
    previous_load_rows: list[dict[str, Any]] = field(default_factory=list)
    # False while an ended interval's energy still waits for its settlement.
    previous_accounted: bool = True
    # Target derived from the last settlement; live tracking overrides it.
    settlement_target_wh: float = 0.0
    target_ready: bool = False
    handover_deadline: datetime | None = None
    live_active: bool = False


@dataclass(slots=True)
class PredictionSample:
    """One lit-interval sample for next-slot linear prediction."""

    index: int
    potential_kwh: float
    baseline_import_kwh: float


@dataclass(slots=True, frozen=True)
class LiveTrackingSources:
    """Counters the controller can follow while an interval is still running."""

    receiver_import_entity_id: str
    shared_entity_id: str
    # Multiplier that turns the shared counter into this site's share
    # (percentage / 100 when the counter is the giver's whole export).
    shared_scale: float = 1.0
    receiver_timestamp_attr: str | None = None
    shared_timestamp_attr: str | None = None
    sharing_paused: bool = False


class CounterTrack:
    """Recent readings of one cumulative counter in Wh, keyed by report time."""

    def __init__(
        self, horizon_seconds: float = ACTIVE_LOAD_LIVE_HISTORY_SECONDS
    ) -> None:
        self._horizon = horizon_seconds
        self._times: list[float] = []
        self._values: list[float] = []

    def __len__(self) -> int:
        return len(self._times)

    def clear(self) -> None:
        self._times.clear()
        self._values.clear()

    def add(self, timestamp: float, value_wh: float) -> None:
        if self._times:
            if value_wh < self._values[-1] - 1e-6:
                # The counter went backwards (reset or restore): the older
                # readings no longer belong to the same series.
                self.clear()
            elif timestamp <= self._times[-1]:
                return
        self._times.append(timestamp)
        self._values.append(value_wh)
        # Keep one reading older than the horizon so a value can still be
        # interpolated right at its edge.
        drop = bisect.bisect_right(self._times, timestamp - self._horizon) - 1
        if drop > 0:
            del self._times[:drop]
            del self._values[:drop]

    @property
    def latest(self) -> tuple[float, float] | None:
        if not self._times:
            return None
        return self._times[-1], self._values[-1]

    @property
    def first_time(self) -> float | None:
        return self._times[0] if self._times else None

    def value_at(self, timestamp: float) -> float | None:
        """Interpolate the counter at a moment; None before the first reading.

        After the last reading the value stays flat: looking further ahead is
        the caller's job, because it depends on how the counter reports.
        """
        if not self._times or timestamp < self._times[0]:
            return None
        if timestamp >= self._times[-1]:
            return self._values[-1]
        index = bisect.bisect_right(self._times, timestamp)
        t0, t1 = self._times[index - 1], self._times[index]
        v0, v1 = self._values[index - 1], self._values[index]
        if t1 <= t0:
            return v1
        return v0 + (v1 - v0) * (timestamp - t0) / (t1 - t0)

    def bracket(self, timestamp: float) -> tuple[float, float, float, float] | None:
        """Return the readings either side of a moment as (t0, v0, t1, v1).

        After the last reading both sides are that reading; before the first
        there is nothing to return.
        """
        if not self._times or timestamp < self._times[0]:
            return None
        if timestamp >= self._times[-1]:
            return self._times[-1], self._values[-1], self._times[-1], self._values[-1]
        index = bisect.bisect_right(self._times, timestamp)
        return (
            self._times[index - 1],
            self._values[index - 1],
            self._times[index],
            self._values[index],
        )

    def typical_gap_seconds(self) -> float | None:
        """Usual time between readings, or None while too few have arrived."""
        if len(self._times) < 3:
            return None
        gaps = [
            later - earlier
            for earlier, later in zip(self._times, self._times[1:], strict=False)
        ]
        # The low median ignores the one long pause a feed that only reports
        # changes leaves behind after a quiet spell (a night without export).
        return statistics.median_low(gaps)

    def trailing_delta(
        self, window_seconds: float, min_span_seconds: float
    ) -> tuple[float, float, float] | None:
        """Return (energy_wh, start, end) for the window ending at the last reading."""
        if not self._times:
            return None
        end = self._times[-1]
        start = max(end - window_seconds, self._times[0])
        if end - start < min_span_seconds:
            return None
        start_value = self.value_at(start)
        if start_value is None:
            return None
        return self._values[-1] - start_value, start, end


@dataclass(slots=True)
class LiveBudget:
    """Shared energy expected to be left over when the running interval ends."""

    ok: bool
    reason: str
    # Positive: energy the loads may still take. Negative: the house already
    # draws more than its share.
    leftover_wh: float = 0.0
    shared_so_far_wh: float = 0.0
    shared_projected_wh: float = 0.0
    base_so_far_wh: float = 0.0
    base_projected_wh: float = 0.0
    shared_rate_w: float = 0.0
    base_rate_w: float = 0.0
    import_age_s: float | None = None
    shared_age_s: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "leftover_wh": round(self.leftover_wh, 2),
            "shared_so_far_wh": round(self.shared_so_far_wh, 2),
            "shared_projected_wh": round(self.shared_projected_wh, 2),
            "base_so_far_wh": round(self.base_so_far_wh, 2),
            "base_projected_wh": round(self.base_projected_wh, 2),
            "shared_rate_w": round(self.shared_rate_w, 1),
            "base_rate_w": round(self.base_rate_w, 1),
            "import_age_s": (
                round(self.import_age_s, 1) if self.import_age_s is not None else None
            ),
            "shared_age_s": (
                round(self.shared_age_s, 1) if self.shared_age_s is not None else None
            ),
        }


def house_counter_at(
    import_track: CounterTrack, load_track: CounterTrack, timestamp: float
) -> float | None:
    """House consumption counter (import minus controlled loads) at a moment.

    The loads are taken out at the import readings themselves and only the
    remainder is interpolated between them. Interpolating the raw import would
    smear a short load run across the whole gap between two readings of a slow
    meter, and part of a run from the end of one interval would show up as
    house consumption in the next.
    """
    readings = import_track.bracket(timestamp)
    if readings is None:
        return None
    t0, v0, t1, v1 = readings
    load0 = load_track.value_at(t0)
    load1 = load_track.value_at(t1)
    if load0 is None or load1 is None:
        return None
    base0 = v0 - load0
    if t1 <= t0:
        return base0
    return base0 + ((v1 - load1) - base0) * (timestamp - t0) / (t1 - t0)


@dataclass(slots=True, frozen=True)
class LiveIntervalRecord:
    """A live-tracked interval waiting to be judged against its own counters."""

    start: float
    end: float
    shared_scale: float
    owned_wh: float
    min_start_wh: float


def compute_live_budget(
    *,
    now: float,
    interval_start: float,
    interval_end: float,
    import_track: CounterTrack,
    shared_track: CounterTrack,
    load_track: CounterTrack,
    shared_scale: float,
    load_energy_in_interval_wh: float,
    min_silence_seconds: float,
) -> LiveBudget:
    """Project the leftover shared energy at the end of the running interval.

    Settlement gives the receiver ``min(shared, import)`` per interval, so
    whatever part of ``shared`` exceeds ``import`` when the interval closes is
    lost. Both sides are followed on their own clock, because the two counters
    rarely report at the same moment:

        shared at end = shared so far + shared rate x time left
        house  at end = house so far  + house rate  x time left
        leftover      = shared at end - house at end - load energy so far

    "House" is the import with the controlled loads taken out, so the loads'
    own draw is not mistaken for a busier house.
    """
    interval_seconds = interval_end - interval_start
    max_gap = interval_seconds * ACTIVE_LOAD_LIVE_MAX_GAP_FRACTION
    max_age_cap = interval_seconds * ACTIVE_LOAD_LIVE_MAX_AGE_FRACTION

    def allowed_silence(gap: float | None) -> float:
        return min(max(min_silence_seconds, 2.0 * (gap or 0.0)), max_age_cap)

    def rate_window(gap: float | None) -> float:
        return min(
            max(ACTIVE_LOAD_LIVE_RATE_WINDOW_SECONDS, 2.0 * (gap or 0.0)),
            interval_seconds,
        )

    # ---- house side: import minus the controlled loads
    import_latest = import_track.latest
    if import_latest is None:
        return LiveBudget(False, "no_import_reading")
    import_time, import_value = import_latest
    import_age = max(now - import_time, 0.0)
    import_gap = import_track.typical_gap_seconds()
    if import_gap is not None and import_gap > max_gap:
        return LiveBudget(False, "import_feed_too_slow", import_age_s=import_age)
    if import_age > allowed_silence(import_gap):
        # Unlike the shared side, a quiet import counter cannot be read as
        # "nothing imported": that would invent leftover energy.
        return LiveBudget(False, "import_reading_stale", import_age_s=import_age)

    def base_at(timestamp: float) -> float | None:
        return house_counter_at(import_track, load_track, timestamp)

    base_at_start = base_at(interval_start)
    base_at_import = base_at(import_time)
    if base_at_start is None or base_at_import is None:
        return LiveBudget(False, "no_reading_at_interval_start", import_age_s=import_age)
    window = rate_window(import_gap)
    window_start = max(import_time - window, import_track.first_time or import_time)
    base_at_window_start = base_at(window_start)
    if (
        base_at_window_start is None
        or import_time - window_start < ACTIVE_LOAD_LIVE_MIN_RATE_SPAN_SECONDS
    ):
        return LiveBudget(False, "import_rate_unknown", import_age_s=import_age)
    base_rate_w = max(
        (base_at_import - base_at_window_start) * 3600.0 / (import_time - window_start),
        0.0,
    )
    base_so_far = 0.0
    if import_time > interval_start:
        base_so_far = max(base_at_import - base_at_start, 0.0)
    base_projected = base_so_far + base_rate_w * (
        interval_end - max(import_time, interval_start)
    ) / 3600.0

    # ---- shared side
    shared_latest = shared_track.latest
    if shared_latest is None:
        return LiveBudget(False, "no_shared_reading", import_age_s=import_age)
    shared_time, shared_value = shared_latest
    shared_age = max(now - shared_time, 0.0)
    shared_gap = shared_track.typical_gap_seconds()
    if shared_gap is not None and shared_gap > max_gap:
        return LiveBudget(
            False,
            "shared_feed_too_slow",
            import_age_s=import_age,
            shared_age_s=shared_age,
        )
    shared_at_start = shared_track.value_at(interval_start)
    if shared_at_start is None:
        return LiveBudget(
            False,
            "no_reading_at_interval_start",
            import_age_s=import_age,
            shared_age_s=shared_age,
        )
    shared_delta = shared_track.trailing_delta(
        rate_window(shared_gap), ACTIVE_LOAD_LIVE_MIN_RATE_SPAN_SECONDS
    )
    shared_rate_w = 0.0
    if shared_delta is not None:
        shared_wh, shared_from, shared_to = shared_delta
        shared_rate_w = max(
            shared_scale * shared_wh * 3600.0 / (shared_to - shared_from), 0.0
        )
    shared_so_far = 0.0
    if shared_time > interval_start:
        shared_so_far = shared_scale * max(shared_value - shared_at_start, 0.0)
    flow_from = max(shared_time, interval_start)
    flow_until = interval_end
    silence = allowed_silence(shared_gap)
    if shared_age > silence:
        # The feed has gone quiet for longer than its own rhythm allows: the
        # giver stopped exporting or the link is down. Count nothing beyond
        # the point where the next reading was due - erring towards unused
        # energy is cheaper than running loads on energy that is not there.
        flow_until = min(shared_time + silence, interval_end)
    shared_projected = shared_so_far + shared_rate_w * max(
        flow_until - flow_from, 0.0
    ) / 3600.0

    return LiveBudget(
        True,
        "ok",
        leftover_wh=shared_projected - base_projected - load_energy_in_interval_wh,
        shared_so_far_wh=shared_so_far,
        shared_projected_wh=shared_projected,
        base_so_far_wh=base_so_far,
        base_projected_wh=base_projected,
        shared_rate_w=shared_rate_w,
        base_rate_w=base_rate_w,
        import_age_s=import_age,
        shared_age_s=shared_age,
    )


def _ols_project_next(values: list[float]) -> float | None:
    """Project one step ahead from evenly spaced samples via OLS."""
    n = len(values)
    if n < 2:
        return None
    # x = 0..n-1; project x = n
    sum_x = (n - 1) * n / 2.0
    sum_xx = (n - 1) * n * (2 * n - 1) / 6.0
    sum_y = sum(values)
    sum_xy = sum(i * y for i, y in enumerate(values))
    denom = n * sum_xx - sum_x * sum_x
    if abs(denom) < 1e-12:
        return values[-1]
    slope = (n * sum_xy - sum_x * sum_y) / denom
    intercept = (sum_y - slope * sum_x) / n
    return intercept + slope * n


def _clamp_projected_step(last_value: float, projected: float) -> float:
    """Limit one-step extrapolation vs last observed sample."""
    max_delta = max(0.5 * abs(last_value), ACTIVE_LOAD_PREDICTION_MIN_STEP_KWH)
    lo = last_value - max_delta
    hi = last_value + max_delta
    return max(0.0, min(hi, max(lo, projected)))


class ActiveLoadController:
    """Measured-power active load controller."""

    def __init__(
        self,
        hass: HomeAssistant,
        manager: Any,
        loads: list[ActiveLoadConfig],
        interval_minutes: int,
    ) -> None:
        self.hass = hass
        self._manager = manager
        self._loads = [
            ActiveLoadRuntime(config=load_cfg)
            for load_cfg in sorted(loads, key=lambda i: i.priority)
        ]
        self._interval_minutes = interval_minutes
        self._tick_unsub: CALLBACK_TYPE | None = None
        self._state_unsubs: list[CALLBACK_TYPE] = []
        self._interval = ActiveLoadIntervalState()
        self._last_monotonic: float | None = None
        self._calibration_lock = asyncio.Lock()
        self._calibration_in_progress = False
        self._calibration_last_result: dict[str, int] | None = None
        self._calibration_last_finished_at: datetime | None = None
        self._last_unused_shared_wh: float | None = None
        self._last_interval_base_target_wh: float | None = None
        self._cumulative_mopped_up_wh: float = 0.0
        self._cumulative_overshoot_wh: float = 0.0
        self._cumulative_undershoot_wh: float = 0.0
        self._prediction_history: list[PredictionSample] = []
        self._prediction_next_index: int = 0
        self._predicted_potential_kwh: float | None = None
        self._predicted_baseline_kwh: float | None = None
        self._import_track = CounterTrack()
        self._shared_track = CounterTrack()
        self._load_track = CounterTrack()
        self._load_energy_total_wh: float = 0.0
        self._live_source_key: tuple[str, str] | None = None
        self._live_budget: LiveBudget | None = None
        self._live_shared_scale: float = 1.0
        self._pending_live_record: LiveIntervalRecord | None = None
        # Switches a previous run left on; switched off once they report in.
        self._recover_switches: set[str] = set()
        self._persisted_owned: list[str] | None = None
        self._restore_estimated_power()
        self._restore_cumulative_stats()
        self._restore_owned_switches()

    @property
    def has_loads(self) -> bool:
        return bool(self._loads)

    @property
    def calibration_in_progress(self) -> bool:
        return self._calibration_in_progress

    @property
    def control_enabled(self) -> bool:
        return bool(
            self._opt(
                CONF_ACTIVE_LOAD_CONTROL_ENABLED,
                DEFAULT_ACTIVE_LOAD_CONTROL_ENABLED,
            )
        )

    def _opt(self, key: str, default: Any) -> Any:
        return self._manager.get_option(key, default)

    def _restore_estimated_power(self) -> None:
        get_estimates = getattr(self._manager, "get_active_load_estimated_power_map", None)
        if not callable(get_estimates):
            return
        estimates = get_estimates()
        for load in self._loads:
            power = estimates.get(load.config.switch_entity_id)
            if power is not None and power > 0:
                load.estimated_power_w = power

    def _restore_cumulative_stats(self) -> None:
        get_stats = getattr(self._manager, "get_active_load_cumulative_stats", None)
        if not callable(get_stats):
            return
        stats = get_stats()
        self._cumulative_mopped_up_wh = max(float(stats.get("mopped_up_wh", 0.0)), 0.0)
        self._cumulative_overshoot_wh = max(float(stats.get("overshoot_wh", 0.0)), 0.0)
        self._cumulative_undershoot_wh = max(
            float(stats.get("undershoot_wh", 0.0)), 0.0
        )

    def _restore_owned_switches(self) -> None:
        get_owned = getattr(self._manager, "get_active_load_owned_switches", None)
        if not callable(get_owned):
            return
        owned = [str(item) for item in get_owned()]
        self._persisted_owned = sorted(owned)
        self._recover_switches = set(owned)

    def _persist_ownership(self) -> None:
        """Record which switches are on because of this controller."""
        persist = getattr(
            self._manager, "async_persist_active_load_owned_switches", None
        )
        if not callable(persist):
            return
        owned = sorted(
            {load.config.switch_entity_id for load in self._loads if load.owns_switch}
            | self._recover_switches
        )
        if owned == self._persisted_owned:
            return
        self._persisted_owned = owned
        self.hass.async_create_task(persist(owned))

    async def _async_recover_orphans(self) -> None:
        """Switch off loads that a previous run turned on and never released.

        After a crash or a restart the interval target is gone, so a load that
        is still on would run with nothing to stop it. Off is the safe state;
        the next interval starts it again if there is energy to take.
        """
        if not self._recover_switches:
            return
        loads = {load.config.switch_entity_id: load for load in self._loads}
        for switch_entity_id in sorted(self._recover_switches):
            load = loads.get(switch_entity_id)
            if load is None:
                self._recover_switches.discard(switch_entity_id)
                continue
            self._refresh_single_load_state(load)
            if not load.switch_available:
                # The switch has not reported yet (still starting up): retry.
                continue
            self._recover_switches.discard(switch_entity_id)
            if load.switch_is_on and not load.owns_switch:
                _LOGGER.warning(
                    "Active load %s was left on by a previous run; switching it off",
                    switch_entity_id,
                )
                await self._async_turn_off_load(
                    load, reason="restart_recovery", force=True
                )
        self._persist_ownership()

    async def async_release_owned_loads(self, reason: str) -> None:
        """Switch off every load this controller turned on."""
        for load in self._loads:
            if load.owns_switch:
                await self._async_turn_off_load(load, reason=reason, force=True)

    def _persist_cumulative_stats(self) -> None:
        update = getattr(self._manager, "update_active_load_cumulative_stats", None)
        if not callable(update):
            return
        update(
            mopped_up_wh=self._cumulative_mopped_up_wh,
            overshoot_wh=self._cumulative_overshoot_wh,
            undershoot_wh=self._cumulative_undershoot_wh,
        )

    def reset_cumulative_stats(self) -> None:
        """Clear in-memory ACL cumulative counters."""
        self._cumulative_mopped_up_wh = 0.0
        self._cumulative_overshoot_wh = 0.0
        self._cumulative_undershoot_wh = 0.0
        self._persist_cumulative_stats()

    def _schedule_persist_estimate(self, load: ActiveLoadRuntime) -> None:
        if load.estimated_power_w is None:
            return
        persist = getattr(self._manager, "async_persist_active_load_estimated_power", None)
        if not callable(persist):
            return
        self.hass.async_create_task(
            persist(load.config.switch_entity_id, load.estimated_power_w)
        )

    async def async_setup(self) -> None:
        self._subscribe_entities()
        self._schedule_tick()

    async def async_unload(self) -> None:
        if self._tick_unsub is not None:
            self._tick_unsub()
            self._tick_unsub = None
        for unsub in self._state_unsubs:
            unsub()
        self._state_unsubs.clear()
        await self.async_release_owned_loads("unload")

    def _notify_entity_update(self) -> None:
        notify = getattr(self._manager, "notify_entities_update", None)
        if callable(notify):
            notify()

    async def async_calibrate_loads(
        self, context: Context | None = None
    ) -> dict[str, int]:
        """Sequentially learn baseline load power from real measurements.

        Switch calls run as the user in ``context`` so Home Assistant checks
        that user's permission on each switch.
        """
        async with self._calibration_lock:
            self._calibration_in_progress = True
            self._notify_entity_update()
            _LOGGER.info("Active load calibration started")
            try:
                startup_grace = int(
                    self._opt(
                        CONF_ACTIVE_LOAD_STARTUP_GRACE_SECONDS,
                        DEFAULT_ACTIVE_LOAD_STARTUP_GRACE_SECONDS,
                    )
                )
                min_on = int(
                    self._opt(
                        CONF_ACTIVE_LOAD_MIN_ON_SECONDS,
                        DEFAULT_ACTIVE_LOAD_MIN_ON_SECONDS,
                    )
                )
                learn_seconds = max(min_on, startup_grace + 1)
                switch_on_wait_seconds = max(60, startup_grace + 1)
                min_active_power = float(
                    self._opt(
                        CONF_ACTIVE_LOAD_MIN_ACTIVE_POWER_W,
                        DEFAULT_ACTIVE_LOAD_MIN_ACTIVE_POWER_W,
                    )
                )
                calibrated = 0
                considered = 0

                for load in self._loads:
                    self._refresh_single_load_state(load)
                    if not load.config.enabled or not load.switch_available:
                        _LOGGER.info(
                            "Active load calibration skipped for %s (enabled=%s available=%s)",
                            load.config.switch_entity_id,
                            load.config.enabled,
                            load.switch_available,
                        )
                        continue
                    considered += 1
                    started_by_calibration = False
                    try:
                        _LOGGER.info(
                            "Active load calibration learning %s for %ss",
                            load.config.switch_entity_id,
                            learn_seconds,
                        )
                        if not load.switch_is_on:
                            await self._async_turn_on_load(
                                load,
                                reason="calibration",
                                force=True,
                                parent_context=context,
                            )
                            started_by_calibration = True
                            waited_for_on = 0
                            while waited_for_on < switch_on_wait_seconds:
                                self._refresh_single_load_state(load)
                                if load.switch_is_on:
                                    break
                                wait_step = min(2, switch_on_wait_seconds - waited_for_on)
                                await asyncio.sleep(wait_step)
                                waited_for_on += wait_step

                        if not load.switch_is_on:
                            _LOGGER.info(
                                "Active load calibration could not confirm ON state for %s after %ss",
                                load.config.switch_entity_id,
                                switch_on_wait_seconds,
                            )
                            continue

                        # For manually-on loads, allow immediate learning from stable draw.
                        if load.last_start_ts is None:
                            load.last_start_ts = dt_util.now() - timedelta(
                                seconds=startup_grace + 1
                            )

                        timeout_seconds = max(learn_seconds, startup_grace + 60)
                        elapsed = 0
                        poll_seconds = 5
                        previous_estimate = load.estimated_power_w
                        while elapsed < timeout_seconds:
                            wait_step = min(poll_seconds, timeout_seconds - elapsed)
                            await asyncio.sleep(wait_step)
                            elapsed += wait_step
                            self._refresh_single_load_state(load)
                            self._update_learning(load)
                            if load.estimated_power_w is not None:
                                break
                        _LOGGER.info(
                            "Active load calibration window for %s: %ss (threshold=%.1fW measured=%.1fW)",
                            load.config.switch_entity_id,
                            elapsed,
                            min_active_power,
                            load.measured_power_w,
                        )
                        if load.estimated_power_w is not None:
                            calibrated += 1
                            _LOGGER.info(
                                "Active load calibration learned %s: %.1fW (measured=%.1fW)",
                                load.config.switch_entity_id,
                                load.estimated_power_w,
                                load.measured_power_w,
                            )
                        else:
                            _LOGGER.info(
                                "Active load calibration did not learn %s "
                                "(measured=%.1fW threshold=%.1fW)",
                                load.config.switch_entity_id,
                                load.measured_power_w,
                                min_active_power,
                            )
                        if (
                            previous_estimate is not None
                            and load.estimated_power_w is not None
                            and previous_estimate != load.estimated_power_w
                        ):
                            self._notify_entity_update()
                    except Unauthorized:
                        raise
                    except Exception:  # pragma: no cover - defensive runtime guard
                        _LOGGER.warning(
                            "Active load calibration failed for %s",
                            load.config.switch_entity_id,
                            exc_info=True,
                        )
                    finally:
                        if started_by_calibration:
                            try:
                                await self._async_turn_off_load(
                                    load,
                                    reason="calibration_done",
                                    force=True,
                                    parent_context=context,
                                )
                            except Unauthorized:
                                # Never leave a load that calibration switched on
                                # running because the caller lost access mid-run.
                                _LOGGER.warning(
                                    "Calibration caller may no longer turn off %s; "
                                    "turning it off as the integration",
                                    load.config.switch_entity_id,
                                )
                                await self._async_turn_off_load(
                                    load, reason="calibration_done", force=True
                                )
                            self._refresh_single_load_state(load)

                result = {
                    "calibrated_loads": calibrated,
                    "considered_loads": considered,
                }
                self._calibration_last_result = result
                self._calibration_last_finished_at = dt_util.now()
                _LOGGER.info(
                    "Active load calibration finished: %s",
                    result,
                )
                return result
            finally:
                self._calibration_in_progress = False
                self._notify_entity_update()

    def update_configuration(self, loads: list[ActiveLoadConfig], interval_minutes: int) -> None:
        previous = {load.config.switch_entity_id: load for load in self._loads}
        new_switch_ids = {load_cfg.switch_entity_id for load_cfg in loads}
        for switch_entity_id, prior in previous.items():
            if switch_entity_id not in new_switch_ids and prior.owns_switch:
                self.hass.async_create_task(
                    self._async_turn_off_load(
                        prior, reason="config_removed", force=True
                    )
                )
        runtimes: list[ActiveLoadRuntime] = []
        for load_cfg in sorted(loads, key=lambda i: i.priority):
            runtime = previous.get(load_cfg.switch_entity_id)
            if runtime is None:
                runtime = ActiveLoadRuntime(config=load_cfg)
            else:
                runtime.config = load_cfg
            runtimes.append(runtime)
        self._loads = runtimes
        self._interval_minutes = interval_minutes
        for load in self._loads:
            switch_entity_id = load.config.switch_entity_id
            stored = self._manager.get_active_load_estimated_power_map().get(
                switch_entity_id
            )
            if stored is not None and stored > 0:
                load.estimated_power_w = stored
        for unsub in self._state_unsubs:
            unsub()
        self._state_unsubs.clear()
        self._subscribe_entities()
        # A controller created without loads never started its tick; start it
        # now, otherwise the first load ever added would not be controlled.
        if self._loads and self._tick_unsub is None:
            self._schedule_tick()
        self._persist_ownership()

    def get_interval_measured_kwh(self, interval_id: str) -> float:
        """Return measured ACL energy for the settlement interval, if aligned.

        The interval rolls at the boundary, before settlement runs, so the
        interval being settled is normally the previous one.
        """
        if self._interval.interval_id == interval_id:
            return max(self._interval.measured_total_wh, 0.0) / 1000.0
        if self._interval.previous_interval_id == interval_id:
            return max(self._interval.previous_measured_total_wh, 0.0) / 1000.0
        return 0.0

    def get_interval_owned_measured_kwh(self, interval_id: str) -> float:
        """Return ALC-owned interval energy for prediction, if aligned."""
        if self._interval.interval_id == interval_id:
            return max(self._interval.owned_measured_total_wh, 0.0) / 1000.0
        if self._interval.previous_interval_id == interval_id:
            return max(self._interval.previous_actual_wh, 0.0) / 1000.0
        return 0.0

    @staticmethod
    def _interval_tracking_error_wh(
        *,
        target_wh: float,
        owned_wh: float,
        measured_wh: float,
        min_start_wh: float,
    ) -> float:
        """Compare owned consumption to the budget left after non-owned use."""
        if target_wh <= 0:
            return 0.0
        non_owned_wh = max(measured_wh - owned_wh, 0.0)
        owned_budget_wh = max(target_wh - non_owned_wh, 0.0)
        if (
            owned_wh <= 0
            and min_start_wh > 0
            and owned_budget_wh + 1e-9 < min_start_wh
        ):
            return 0.0
        return owned_budget_wh - owned_wh

    def _smallest_min_start_energy_wh(self) -> float:
        values = [
            self._min_start_energy_wh(load)
            for load in self._loads
            if load.config.enabled
        ]
        positives = [value for value in values if value > 0]
        return min(positives) if positives else 0.0

    def get_interval_archive_snapshot(self, interval_id: str) -> dict[str, Any] | None:
        """Capture per-load energy and tank-full flags for the archive."""
        if self._interval.interval_id == interval_id:
            return {
                "mopped_wh": max(self._interval.measured_total_wh, 0.0),
                "loads": self._load_archive_rows(),
            }
        if self._interval.previous_interval_id == interval_id:
            return {
                "mopped_wh": max(self._interval.previous_measured_total_wh, 0.0),
                "loads": list(self._interval.previous_load_rows),
            }
        return None

    def _load_archive_rows(self) -> list[dict[str, Any]]:
        return [
            {
                "switch_entity_id": load.config.switch_entity_id,
                "energy_wh": load.interval_energy_wh,
                "target_wh": load.allocated_target_wh,
                "idle_latched": bool(
                    self._interval.interval_id
                    and load.idle_latched_until_interval_id
                    == self._interval.interval_id
                ),
            }
            for load in self._loads
        ]

    @staticmethod
    def _predict_unused_budget_wh(
        *,
        unused_shared_kwh: float,
        shared_energy_kwh: float | None,
        expected_shared_kwh: float | None,
        receiver_import_kwh: float | None,
        active_load_kwh: float | None,
    ) -> tuple[float, float]:
        """Predict next-interval ALC budget from the interval that just finished.

        Last interval's unused energy is already gone (credited to the supplier).
        Using only that value creates an every-other-slot dead zone: a successful
        ALC soak drives unused to ~0, so the following slot gets target 0 and its
        surplus is lost forever.

        Instead, remove ALC's own consumption from import to recover the house
        baseline, then estimate how much shared energy would go unused if ALC
        stayed off under the same conditions:

            predicted = max(0, potential_shared - max(0, import - alc))

        When ALC did not run, this equals measured unused. When ALC soaked the
        leftover, it stays near the soaked amount so the next slot still fires.
        """
        unused_wh = max(unused_shared_kwh * 1000.0, 0.0)
        if (
            receiver_import_kwh is None
            or (shared_energy_kwh is None and expected_shared_kwh is None)
        ):
            return unused_wh, unused_wh

        potential_kwh = (
            expected_shared_kwh
            if expected_shared_kwh is not None
            else float(shared_energy_kwh or 0.0)
        )
        alc_kwh = max(float(active_load_kwh or 0.0), 0.0)
        baseline_import_kwh = max(float(receiver_import_kwh) - alc_kwh, 0.0)
        predicted_wh = max(potential_kwh - baseline_import_kwh, 0.0) * 1000.0
        return unused_wh, predicted_wh

    def _append_prediction_sample(
        self,
        *,
        potential_kwh: float,
        baseline_import_kwh: float,
    ) -> None:
        """Append a lit-interval sample; skip dark / zero-potential slots."""
        if potential_kwh <= 0:
            return
        sample = PredictionSample(
            index=self._prediction_next_index,
            potential_kwh=potential_kwh,
            baseline_import_kwh=max(baseline_import_kwh, 0.0),
        )
        self._prediction_next_index += 1
        self._prediction_history.append(sample)
        overflow = len(self._prediction_history) - ACTIVE_LOAD_PREDICTION_HISTORY_SIZE
        if overflow > 0:
            del self._prediction_history[:overflow]

    def _linear_next_interval_budget_wh(
        self,
        *,
        unused_shared_kwh: float,
        shared_energy_kwh: float | None,
        expected_shared_kwh: float | None,
        receiver_import_kwh: float | None,
        active_load_kwh: float | None,
        missed_intervals: int = 0,
    ) -> tuple[float, float]:
        """Append last-interval sample and linearly project next-slot leftover."""
        unused_wh, last_interval_wh = self._predict_unused_budget_wh(
            unused_shared_kwh=unused_shared_kwh,
            shared_energy_kwh=shared_energy_kwh,
            expected_shared_kwh=expected_shared_kwh,
            receiver_import_kwh=receiver_import_kwh,
            active_load_kwh=active_load_kwh,
        )
        if missed_intervals > 0:
            # These deltas span several intervals (a settlement was missed).
            # Read as one interval they would inflate the next target several
            # times over, so start the trend again instead.
            self._clear_share_prediction()
            return unused_wh, 0.0

        potential_kwh: float | None = None
        baseline_kwh: float | None = None
        if (
            receiver_import_kwh is not None
            and (shared_energy_kwh is not None or expected_shared_kwh is not None)
        ):
            potential_kwh = (
                expected_shared_kwh
                if expected_shared_kwh is not None
                else float(shared_energy_kwh or 0.0)
            )
            alc_kwh = max(float(active_load_kwh or 0.0), 0.0)
            baseline_kwh = max(float(receiver_import_kwh) - alc_kwh, 0.0)
            if potential_kwh <= 0:
                # Nothing was shared in the interval that just ended. Projecting
                # from the earlier lit samples would keep their target alive for
                # as long as the giver exports nothing, and the loads would run
                # on grid energy while being booked as mop-up.
                self._clear_share_prediction()
                return unused_wh, 0.0
            self._append_prediction_sample(
                potential_kwh=potential_kwh,
                baseline_import_kwh=baseline_kwh,
            )

        if len(self._prediction_history) < 2:
            self._predicted_potential_kwh = potential_kwh
            self._predicted_baseline_kwh = baseline_kwh
            return unused_wh, last_interval_wh

        potentials = [s.potential_kwh for s in self._prediction_history]
        baselines = [s.baseline_import_kwh for s in self._prediction_history]
        projected_potential = _ols_project_next(potentials)
        projected_baseline = _ols_project_next(baselines)
        if projected_potential is None or projected_baseline is None:
            self._predicted_potential_kwh = potential_kwh
            self._predicted_baseline_kwh = baseline_kwh
            return unused_wh, last_interval_wh

        last_potential = potentials[-1]
        last_baseline = baselines[-1]
        next_potential = _clamp_projected_step(last_potential, projected_potential)
        next_baseline = _clamp_projected_step(last_baseline, projected_baseline)
        self._predicted_potential_kwh = next_potential
        self._predicted_baseline_kwh = next_baseline
        base_target_wh = max(0.0, next_potential - next_baseline) * 1000.0
        return unused_wh, base_target_wh

    def pause_for_zero_allocation(self) -> None:
        """Drop soak targets while the contractual share is 0%."""
        self._clear_share_prediction()
        self._last_interval_base_target_wh = 0.0
        self._interval.interval_target_wh = 0.0
        self._interval.settlement_target_wh = 0.0
        self._interval.live_active = False
        self._interval.correction_wh = 0.0
        for load in self._loads:
            load.allocated_target_wh = 0.0
        self.hass.async_create_task(self._async_release_paused_loads())

    async def _async_release_paused_loads(self) -> None:
        for load in list(self._loads):
            await self._async_maybe_stop_owned(load, "allocation_paused")

    def _clear_share_prediction(self) -> None:
        self._prediction_history.clear()
        self._prediction_next_index = 0
        self._predicted_potential_kwh = None
        self._predicted_baseline_kwh = None

    def notify_processed_interval(
        self,
        unused_shared_kwh: float,
        *,
        shared_energy_kwh: float | None = None,
        expected_shared_kwh: float | None = None,
        receiver_import_kwh: float | None = None,
        active_load_kwh: float | None = None,
        sharing_paused: bool = False,
        missed_intervals: int = 0,
    ) -> None:
        now = dt_util.now()
        # Ensure availability/power state is fresh, especially after startup/recovery,
        # before estimating this interval's capacity.
        self._refresh_all_states()
        # Apply the newly processed interval's budget to the running control window.
        interval_start, interval_end = get_current_interval(now, self._interval_minutes)
        interval_id = interval_id_from_boundaries(interval_start, interval_end)

        if self._interval.interval_id != interval_id:
            self._roll_interval(interval_id, interval_start, interval_end)

        if sharing_paused:
            self._clear_share_prediction()
            unused_wh = max(unused_shared_kwh * 1000.0, 0.0)
            base_target_wh = 0.0
        else:
            unused_wh, base_target_wh = self._linear_next_interval_budget_wh(
                unused_shared_kwh=unused_shared_kwh,
                shared_energy_kwh=shared_energy_kwh,
                expected_shared_kwh=expected_shared_kwh,
                receiver_import_kwh=receiver_import_kwh,
                active_load_kwh=active_load_kwh,
                missed_intervals=missed_intervals,
            )
        self._last_unused_shared_wh = unused_wh
        self._last_interval_base_target_wh = base_target_wh

        # An interval steered from live counters has no fixed target to be
        # measured against. It is judged from the counters themselves once the
        # readings around both of its boundaries are in (see
        # _review_live_interval), so nothing is booked for it here.
        previous_live = self._interval.previous_live_tracked
        if previous_live:
            error_wh = 0.0
        else:
            error_wh = self._interval_tracking_error_wh(
                target_wh=self._interval.previous_target_wh,
                owned_wh=self._interval.previous_actual_wh,
                measured_wh=self._interval.previous_measured_total_wh,
                min_start_wh=self._smallest_min_start_energy_wh(),
            )

        # Accumulate mopped-up energy from ALC-owned consumption only.
        # External/manual ON energy still counts in measured_total for control
        # remaining, but must not inflate mopped/overshoot or correction.
        self._cumulative_mopped_up_wh += self._interval.previous_actual_wh
        if error_wh < 0:
            # Owned loads consumed more than targeted (overshoot).
            self._cumulative_overshoot_wh += -error_wh
        elif error_wh > 0:
            # Budget was available but not fully consumed by owned loads (undershoot).
            self._cumulative_undershoot_wh += error_wh
        self._interval.previous_accounted = True
        self._persist_cumulative_stats()
        gain = float(self._opt(CONF_ACTIVE_LOAD_CORRECTION_GAIN, DEFAULT_ACTIVE_LOAD_CORRECTION_GAIN))
        max_corr = float(self._opt(CONF_ACTIVE_LOAD_MAX_CORRECTION_WH, DEFAULT_ACTIVE_LOAD_MAX_CORRECTION_WH))
        deadband_wh = float(
            self._opt(
                CONF_ACTIVE_LOAD_ENERGY_DEADBAND_WH,
                DEFAULT_ACTIVE_LOAD_ENERGY_DEADBAND_WH,
            )
        )
        # The correction term compensates the fixed-target predictor; a live
        # interval was not driven by it, so there is nothing to correct.
        if sharing_paused or previous_live or abs(error_wh) <= deadband_wh:
            correction_wh = 0.0
        else:
            correction_wh = max(-max_corr, min(max_corr, gain * error_wh))
        capacity_wh = self._estimate_interval_capacity_wh(interval_end)

        if not previous_live:
            self._interval.previous_tracking_error_wh = error_wh
        self._interval.correction_wh = correction_wh
        if sharing_paused:
            settlement_target_wh = 0.0
        else:
            settlement_target_wh = max(
                0.0, min(base_target_wh + correction_wh, capacity_wh)
            )
        self._interval.settlement_target_wh = settlement_target_wh
        self._interval.target_ready = True
        if sharing_paused:
            self._interval.live_active = False
        if not self._interval.live_active:
            self._interval.interval_target_wh = settlement_target_wh

        _LOGGER.info(
            "Active load interval %s: unused=%.3fWh predicted=%.3fWh "
            "pot=%.3fkWh base=%.3fkWh samples=%d corr=%.3fWh "
            "cap=%.3fWh target=%.3fWh live=%s available_loads=%d estimated_loads=%d",
            interval_id,
            unused_wh,
            base_target_wh,
            self._predicted_potential_kwh or 0.0,
            self._predicted_baseline_kwh or 0.0,
            len(self._prediction_history),
            correction_wh,
            capacity_wh,
            self._interval.interval_target_wh,
            self._interval.live_active,
            len([load for load in self._loads if self._is_load_available(load)]),
            len(
                [
                    load
                    for load in self._loads
                    if load.estimated_power_w is not None and load.config.enabled
                ]
            ),
        )

    @staticmethod
    def _settled_tracking_error_wh(
        *,
        unused_wh: float,
        potential_wh: float,
        import_wh: float,
        owned_wh: float,
        min_start_wh: float,
    ) -> float:
        """Judge a live-tracked interval by its settlement.

        Negative: energy the controller's loads drew beyond the share, which
        was paid for. Positive: shared energy still left unused.
        """
        overshoot_wh = min(max(owned_wh, 0.0), max(import_wh - potential_wh, 0.0))
        if overshoot_wh > 0:
            return -overshoot_wh
        # Leftover smaller than the smallest load's minimum run could not have
        # been taken without overshooting, so it is not counted against the
        # controller unless it did run something.
        if owned_wh <= 0 and min_start_wh > 0 and unused_wh + 1e-9 < min_start_wh:
            return 0.0
        return max(unused_wh, 0.0)

    def get_snapshot(self) -> dict[str, Any]:
        now = dt_util.now()
        seconds_remaining = 0
        if self._interval.interval_end is not None:
            seconds_remaining = max(0, int((self._interval.interval_end - now).total_seconds()))
        return {
            "target_wh": self._interval.interval_target_wh,
            "measured_wh": self._interval.measured_total_wh,
            "owned_measured_wh": self._interval.owned_measured_total_wh,
            "remaining_wh": max(0.0, self._interval.interval_target_wh - self._interval.measured_total_wh),
            "tracking_error_wh": self._interval.previous_tracking_error_wh,
            "applied_correction_wh": self._interval.correction_wh,
            "seconds_remaining": seconds_remaining,
            "available_load_count": len(
                [load for load in self._loads if self._is_load_available(load)]
            ),
            "configured_load_count": len(self._loads),
            "estimated_load_count": len(
                [
                    load
                    for load in self._loads
                    if load.estimated_power_w is not None and load.config.enabled
                ]
            ),
            "control_enabled": self.control_enabled,
            "calibration_in_progress": self._calibration_in_progress,
            "calibration_last_result": self._calibration_last_result,
            "calibration_last_finished_at": (
                self._calibration_last_finished_at.isoformat()
                if self._calibration_last_finished_at is not None
                else None
            ),
            "interval_id": self._interval.interval_id,
            "live_tracking_enabled": self._live_tracking_enabled(),
            "live_tracking_active": self._interval.live_active,
            "live_budget": (
                self._live_budget.as_dict() if self._live_budget is not None else None
            ),
            "settlement_target_wh": self._interval.settlement_target_wh,
            "last_unused_shared_wh": self._last_unused_shared_wh,
            "last_interval_base_target_wh": self._last_interval_base_target_wh,
            "prediction_sample_count": len(self._prediction_history),
            "predicted_potential_kwh": self._predicted_potential_kwh,
            "predicted_baseline_kwh": self._predicted_baseline_kwh,
            "cumulative_mopped_up_wh": self._cumulative_mopped_up_wh,
            "cumulative_overshoot_wh": self._cumulative_overshoot_wh,
            "cumulative_undershoot_wh": self._cumulative_undershoot_wh,
            "loads": [
                {
                    "switch_entity_id": load.config.switch_entity_id,
                    "power_sensor_entity_id": load.config.power_sensor_entity_id,
                    "priority": load.config.priority,
                    "enabled": load.config.enabled,
                    "switch_is_on": load.switch_is_on,
                    "switch_available": load.switch_available,
                    "measured_power_w": load.measured_power_w,
                    "estimated_power_w": load.estimated_power_w,
                    "owns_switch": load.owns_switch,
                    "accepting_power": load.accepting_power,
                    "startup_probing": load.startup_probing,
                    "idle_latched": bool(
                        self._interval.interval_id
                        and load.idle_latched_until_interval_id == self._interval.interval_id
                    ),
                    "manually_excluded": bool(
                        self._interval.interval_id
                        and load.manually_excluded_until_interval_id
                        == self._interval.interval_id
                    ),
                    "interval_energy_wh": load.interval_energy_wh,
                    "allocated_target_wh": load.allocated_target_wh,
                    "scheduled_runtime_s": load.scheduled_runtime_s,
                    "skip_reason": load.skip_reason,
                    "last_start_ts": (
                        load.last_start_ts.isoformat() if load.last_start_ts else None
                    ),
                    "last_stop_ts": (
                        load.last_stop_ts.isoformat() if load.last_stop_ts else None
                    ),
                    "idle_backoff_until": (
                        load.idle_backoff_until.isoformat()
                        if load.idle_backoff_until
                        else None
                    ),
                }
                for load in self._loads
            ],
        }

    def _subscribe_entities(self) -> None:
        @callback
        def _switch_listener(event: Any) -> None:
            self._handle_switch_change(event)

        @callback
        def _power_listener(event: Any) -> None:
            self._handle_power_change(event)

        for load in self._loads:
            self._state_unsubs.append(
                async_track_state_change_event(self.hass, load.config.switch_entity_id, _switch_listener)
            )
            self._state_unsubs.append(
                async_track_state_change_event(self.hass, load.config.power_sensor_entity_id, _power_listener)
            )
            self._refresh_single_load_state(load)

    def _schedule_tick(self) -> None:
        if self._tick_unsub is not None:
            self._tick_unsub()
        interval = int(self._opt(CONF_ACTIVE_LOAD_CONTROL_TICK_SECONDS, DEFAULT_ACTIVE_LOAD_CONTROL_TICK_SECONDS))

        @callback
        def _tick(_now: datetime) -> None:
            self.hass.async_create_task(self._async_tick())

        self._tick_unsub = async_call_later(self.hass, interval, _tick)

    async def _async_tick(self) -> None:
        try:
            self._integrate_energy()
            await self._apply_control()
        finally:
            self._schedule_tick()

    def _integrate_energy(self) -> None:
        now_mono = time.monotonic()
        now = dt_util.utcnow()
        if self._last_monotonic is None:
            self._last_monotonic = now_mono
            self._load_track.add(now.timestamp(), self._load_energy_total_wh)
            return
        elapsed = max(0.0, now_mono - self._last_monotonic)
        self._last_monotonic = now_mono

        interval_end = self._interval.interval_end
        if interval_end is not None and now >= interval_end:
            # This tick straddles a boundary: book the part before it to the
            # interval that just ended, then start the new one. Rolling here,
            # not when settlement reports ten seconds later, keeps each
            # interval's energy in the interval it was drawn in.
            overrun = (now - interval_end).total_seconds()
            if 0.0 < overrun < elapsed:
                self._accumulate_load_energy(
                    elapsed - overrun, dt_util.as_utc(interval_end)
                )
                elapsed = overrun
            self._begin_interval(now)
        self._accumulate_load_energy(elapsed, now)

    def _accumulate_load_energy(self, elapsed: float, at: datetime) -> None:
        total_wh = 0.0
        owned_wh = 0.0
        for load in self._loads:
            delta_wh = load.measured_power_w * elapsed / 3600.0
            load.interval_energy_wh += delta_wh
            total_wh += load.interval_energy_wh
            self._load_energy_total_wh += delta_wh
            if load.owns_switch:
                owned_wh += delta_wh
            self._update_learning(load)
        # Owned energy is interval-cumulative; add this tick's owned deltas.
        self._interval.owned_measured_total_wh += owned_wh
        self._interval.measured_total_wh = total_wh
        self._load_track.add(at.timestamp(), self._load_energy_total_wh)

    # ------------------------------------------------------------------
    # Live tracking
    # ------------------------------------------------------------------

    def _live_tracking_enabled(self) -> bool:
        return bool(
            self._opt(CONF_ACTIVE_LOAD_LIVE_TRACKING, DEFAULT_ACTIVE_LOAD_LIVE_TRACKING)
        )

    def _live_sources(self) -> LiveTrackingSources | None:
        if not self._live_tracking_enabled():
            return None
        get_sources = getattr(self._manager, "get_live_tracking_sources", None)
        if not callable(get_sources):
            return None
        sources = get_sources()
        return sources if isinstance(sources, LiveTrackingSources) else None

    def _poll_live_counters(self, now: datetime) -> LiveTrackingSources | None:
        """Record the counters' latest reports; returns None when not in use."""
        sources = self._live_sources()
        if sources is None:
            return None
        key = (sources.receiver_import_entity_id, sources.shared_entity_id)
        if key != self._live_source_key:
            self._import_track.clear()
            self._shared_track.clear()
            self._live_source_key = key
        self._sample_counter(
            self._import_track,
            sources.receiver_import_entity_id,
            sources.receiver_timestamp_attr,
            now,
        )
        self._sample_counter(
            self._shared_track,
            sources.shared_entity_id,
            sources.shared_timestamp_attr,
            now,
        )
        return sources

    def _sample_counter(
        self,
        track: CounterTrack,
        entity_id: str,
        timestamp_attr: str | None,
        now: datetime,
    ) -> None:
        state = self.hass.states.get(entity_id)
        if state is None:
            return
        try:
            reading = read_cumulative_source(state, timestamp_attr)
        except ValueError:
            return
        # last_reported also moves when a source repeats an unchanged value,
        # which is what tells a quiet counter from a dead feed.
        reported = (
            reading.measurement_timestamp
            or getattr(state, "last_reported", None)
            or reading.state_last_updated
        )
        if reported is None:
            return
        timestamp = min(dt_util.as_utc(reported).timestamp(), now.timestamp())
        track.add(timestamp, reading.total_kwh * 1000.0)

    def _update_live_target(
        self, now: datetime, sources: LiveTrackingSources | None
    ) -> bool:
        """Set the interval target from live counters; False when not possible."""
        interval_start = self._interval.interval_start
        interval_end = self._interval.interval_end
        if sources is None or interval_start is None or interval_end is None:
            self._live_budget = None
            return False
        if sources.sharing_paused:
            self._live_budget = LiveBudget(False, "sharing_paused")
            return False
        budget = compute_live_budget(
            now=now.timestamp(),
            interval_start=interval_start.timestamp(),
            interval_end=interval_end.timestamp(),
            import_track=self._import_track,
            shared_track=self._shared_track,
            load_track=self._load_track,
            shared_scale=sources.shared_scale,
            load_energy_in_interval_wh=self._interval.measured_total_wh,
            min_silence_seconds=float(
                self._opt(
                    CONF_ACTIVE_LOAD_LIVE_MAX_SILENCE_SECONDS,
                    DEFAULT_ACTIVE_LOAD_LIVE_MAX_SILENCE_SECONDS,
                )
            ),
        )
        self._live_budget = budget
        if not budget.ok:
            return False
        self._live_shared_scale = sources.shared_scale
        self._interval.live_active = True
        self._interval.interval_target_wh = self._interval.measured_total_wh + max(
            budget.leftover_wh, 0.0
        )
        return True

    def _min_start_energy_wh(self, load: ActiveLoadRuntime) -> float:
        """Minimum energy committed by turning a load on (min-on window)."""
        power_w = load.estimated_power_w or load.measured_power_w
        if power_w <= 0:
            return 0.0
        min_on = int(
            self._opt(CONF_ACTIVE_LOAD_MIN_ON_SECONDS, DEFAULT_ACTIVE_LOAD_MIN_ON_SECONDS)
        )
        return power_w * max(min_on, 0) / 3600.0

    def _update_learning(self, load: ActiveLoadRuntime) -> None:
        threshold = float(self._opt(CONF_ACTIVE_LOAD_MIN_ACTIVE_POWER_W, DEFAULT_ACTIVE_LOAD_MIN_ACTIVE_POWER_W))
        startup_grace = int(self._opt(CONF_ACTIVE_LOAD_STARTUP_GRACE_SECONDS, DEFAULT_ACTIVE_LOAD_STARTUP_GRACE_SECONDS))
        now = dt_util.now()
        if not load.switch_is_on:
            return
        # Learn from any ON period (manual, other automation, or integration-owned).
        # Startup grace only applies when we know the recent start timestamp.
        if load.last_start_ts and (now - load.last_start_ts).total_seconds() < startup_grace:
            return
        if load.measured_power_w <= threshold:
            return
        alpha = 0.2
        previous_estimate = load.estimated_power_w
        load.estimated_power_w = (
            load.measured_power_w
            if load.estimated_power_w is None
            else (alpha * load.measured_power_w + (1 - alpha) * load.estimated_power_w)
        )
        if previous_estimate is None or abs(load.estimated_power_w - previous_estimate) >= 5.0:
            _LOGGER.info(
                "Active load learned power for %s: %.1fW (measured=%.1fW)",
                load.config.switch_entity_id,
                load.estimated_power_w,
                load.measured_power_w,
            )
        if (
            previous_estimate is None
            or abs(load.estimated_power_w - previous_estimate) >= 1.0
        ):
            self._schedule_persist_estimate(load)

    async def _apply_control(self) -> None:
        now = dt_util.now()
        sources = self._poll_live_counters(now)
        await self._async_recover_orphans()
        if self._interval.interval_end is None:
            # Without live tracking the first target comes with the first
            # settlement; with it, control can follow the clock straight away.
            if sources is None:
                return
            self._begin_interval(now)
        elif now >= self._interval.interval_end:
            self._begin_interval(now)
        interval_end = self._interval.interval_end
        if interval_end is None:
            return
        self._refresh_all_states()
        if self._calibration_in_progress:
            return

        if not self.control_enabled:
            # Control was switched off while loads were running: hand them
            # back switched off instead of leaving them on with no one in charge.
            await self.async_release_owned_loads("control_disabled")
            return

        live = self._update_live_target(now, sources)
        if not live:
            if self._interval.live_active:
                # Live data dropped out mid-interval: fall back to the target
                # derived from the last settlement.
                self._interval.live_active = False
                self._interval.interval_target_wh = self._interval.settlement_target_wh
            deadline = self._interval.handover_deadline
            if (
                not self._interval.target_ready
                and deadline is not None
                and now < deadline
            ):
                # A new interval has begun but its target is still on the way
                # (settlement runs a few seconds after the boundary). Leave
                # running loads on meanwhile: switching them off here only to
                # start them again cost a relay cycle and half a minute of
                # surplus at every boundary.
                for load in self._loads:
                    if load.pending_stop_after_min_on:
                        await self._async_maybe_stop_owned(load, "interval_end")
                return

        remaining_wh = max(0.0, self._interval.interval_target_wh - self._interval.measured_total_wh)
        deadband_wh = float(self._opt(CONF_ACTIVE_LOAD_ENERGY_DEADBAND_WH, DEFAULT_ACTIVE_LOAD_ENERGY_DEADBAND_WH))
        predictive_stop = bool(self._opt(CONF_ACTIVE_LOAD_PREDICTIVE_EARLY_STOP, DEFAULT_ACTIVE_LOAD_PREDICTIVE_EARLY_STOP))
        predictive_margin = float(self._opt(CONF_ACTIVE_LOAD_PREDICTIVE_MARGIN_WH, DEFAULT_ACTIVE_LOAD_PREDICTIVE_MARGIN_WH))

        if remaining_wh <= deadband_wh:
            for load in self._loads:
                await self._async_maybe_stop_owned(load, "target_reached")
            return

        if predictive_stop:
            tick = int(self._opt(CONF_ACTIVE_LOAD_CONTROL_TICK_SECONDS, DEFAULT_ACTIVE_LOAD_CONTROL_TICK_SECONDS))
            expected_next_wh = sum(
                max(load.measured_power_w, load.estimated_power_w or 0.0) * tick / 3600.0
                for load in self._loads
                if load.switch_is_on and load.owns_switch
            )
            if self._interval.measured_total_wh + expected_next_wh > self._interval.interval_target_wh + deadband_wh + predictive_margin:
                for load in reversed(self._loads):
                    if load.switch_is_on and load.owns_switch:
                        await self._async_maybe_stop_owned(load, "predictive_overshoot")
                        break

        self._allocate_targets(remaining_wh)
        remaining_seconds = max(0.0, (interval_end - now).total_seconds())
        for load in self._loads:
            if not self._is_load_available(load):
                await self._async_maybe_stop_owned(load, "not_available")
                if not load.switch_is_on:
                    load.skip_reason = "not_available"
                continue
            if load.allocated_target_wh > 0 and not load.switch_is_on:
                min_start_wh = self._min_start_energy_wh(load)
                if (
                    min_start_wh > 0
                    and load.allocated_target_wh + 1e-9 < min_start_wh
                ):
                    load.skip_reason = "below_min_start"
                    continue
                if live and self._start_can_wait(load, remaining_seconds):
                    load.skip_reason = "waiting_for_late_start"
                    continue
                await self._async_turn_on_load(load, reason="scheduled")
            elif (
                live
                and load.allocated_target_wh > 0
                and load.owns_switch
                and self._run_can_pause(load, remaining_seconds)
            ):
                await self._async_maybe_stop_owned(load, "late_start_pause")
            elif load.allocated_target_wh <= 0:
                await self._async_maybe_stop_owned(load, "no_allocation")
                if not load.switch_is_on and load.skip_reason != "below_min_start":
                    load.skip_reason = "no_allocation"

    @staticmethod
    def _start_can_wait(load: ActiveLoadRuntime, remaining_seconds: float) -> bool:
        """True while a load would still finish its share if started later.

        The leftover is only known for certain when the interval is nearly
        over: early on it is a projection, and energy a load has already taken
        cannot be given back when the house turns out busier. So each load
        starts as late as it can and still take its share before the boundary.
        A share that needs the whole interval starts at once by the same rule.
        """
        return remaining_seconds > (
            load.scheduled_runtime_s + ACTIVE_LOAD_LATE_START_LEAD_SECONDS
        )

    def _run_can_pause(self, load: ActiveLoadRuntime, remaining_seconds: float) -> bool:
        """True when a running load can stop now and resume for a late finish."""
        min_on = int(self._opt(CONF_ACTIVE_LOAD_MIN_ON_SECONDS, DEFAULT_ACTIVE_LOAD_MIN_ON_SECONDS))
        min_off = int(self._opt(CONF_ACTIVE_LOAD_MIN_OFF_SECONDS, DEFAULT_ACTIVE_LOAD_MIN_OFF_SECONDS))
        slack = max(ACTIVE_LOAD_LATE_START_PAUSE_SLACK_SECONDS, min_on + min_off)
        return remaining_seconds > (
            load.scheduled_runtime_s + ACTIVE_LOAD_LATE_START_LEAD_SECONDS + slack
        )

    def _allocate_targets(self, remaining_wh: float) -> None:
        for load in self._loads:
            load.allocated_target_wh = 0.0
            load.scheduled_runtime_s = 0.0
        remaining_seconds = max(0.0, (self._interval.interval_end - dt_util.now()).total_seconds()) if self._interval.interval_end else 0.0
        for load in self._loads:
            if remaining_wh <= 0:
                break
            if not self._is_load_available(load):
                continue
            p = load.estimated_power_w or load.measured_power_w
            if p <= 0:
                continue
            capacity = p * remaining_seconds / 3600.0
            min_start_wh = self._min_start_energy_wh(load)
            # Skip loads that cannot run their min-on window within the leftover:
            # starting them would guarantee overshoot.
            if (
                not load.switch_is_on
                and min_start_wh > 0
                and remaining_wh + 1e-9 < min_start_wh
            ):
                load.skip_reason = "below_min_start"
                continue
            assigned = min(remaining_wh, capacity)
            if (
                not load.switch_is_on
                and min_start_wh > 0
                and 0 < assigned + 1e-9 < min_start_wh
            ):
                load.skip_reason = "below_min_start"
                continue
            load.allocated_target_wh = assigned
            load.scheduled_runtime_s = assigned * 3600.0 / p if p > 0 else 0.0
            remaining_wh -= assigned
            load.skip_reason = None

    @staticmethod
    def _switch_call_context(parent_context: Context | None) -> Context:
        if parent_context is None:
            return Context()
        return Context(user_id=parent_context.user_id, parent_id=parent_context.id)

    async def _async_turn_on_load(
        self,
        load: ActiveLoadRuntime,
        reason: str,
        *,
        force: bool = False,
        parent_context: Context | None = None,
    ) -> None:
        if not self.control_enabled and not force:
            return
        min_off = int(self._opt(CONF_ACTIVE_LOAD_MIN_OFF_SECONDS, DEFAULT_ACTIVE_LOAD_MIN_OFF_SECONDS))
        now = dt_util.now()
        if load.last_stop_ts and (now - load.last_stop_ts).total_seconds() < min_off:
            return
        context = self._switch_call_context(parent_context)
        # Remember the context before calling: a switch that reports its new
        # state while the call is still running would otherwise look like a
        # manual override and be excluded for the rest of the interval.
        load.last_integration_context_id = context.id
        await self.hass.services.async_call(
            "switch",
            "turn_on",
            {"entity_id": load.config.switch_entity_id},
            blocking=True,
            context=context,
        )
        load.owns_switch = True
        load.startup_probing = True
        load.last_start_ts = now
        load.skip_reason = reason
        self._persist_ownership()
        _LOGGER.info(
            "Active load %s turned on (reason=%s owns=%s)",
            load.config.switch_entity_id,
            reason,
            load.owns_switch,
        )

    async def _async_turn_off_load(
        self,
        load: ActiveLoadRuntime,
        reason: str,
        *,
        force: bool = False,
        parent_context: Context | None = None,
    ) -> None:
        if not self.control_enabled and not force:
            return
        context = self._switch_call_context(parent_context)
        load.last_integration_context_id = context.id
        await self.hass.services.async_call(
            "switch",
            "turn_off",
            {"entity_id": load.config.switch_entity_id},
            blocking=True,
            context=context,
        )
        load.last_stop_ts = dt_util.now()
        load.owns_switch = False
        load.startup_probing = False
        load.skip_reason = reason
        load.pending_stop_after_min_on = False
        self._persist_ownership()
        _LOGGER.info(
            "Active load %s turned off (reason=%s)",
            load.config.switch_entity_id,
            reason,
        )

    async def _async_maybe_stop_owned(self, load: ActiveLoadRuntime, reason: str) -> None:
        if not load.switch_is_on or not load.owns_switch:
            return
        min_on = int(self._opt(CONF_ACTIVE_LOAD_MIN_ON_SECONDS, DEFAULT_ACTIVE_LOAD_MIN_ON_SECONDS))
        now = dt_util.now()
        if load.last_start_ts and (now - load.last_start_ts).total_seconds() < min_on:
            load.pending_stop_after_min_on = True
            return
        await self._async_turn_off_load(load, reason)

    def _begin_interval(self, now: datetime) -> None:
        """Start following the wall-clock interval that contains ``now``."""
        interval_start, interval_end = get_current_interval(now, self._interval_minutes)
        interval_id = interval_id_from_boundaries(interval_start, interval_end)
        if self._interval.interval_id == interval_id:
            return
        self._roll_interval(interval_id, interval_start, interval_end)
        processing_delay = float(
            getattr(self._manager, "processing_delay", DEFAULT_PROCESSING_DELAY)
        )
        self._interval.handover_deadline = dt_util.as_utc(interval_start) + timedelta(
            seconds=processing_delay + ACTIVE_LOAD_HANDOVER_GRACE_SECONDS
        )

    def _review_live_interval(self, record: LiveIntervalRecord) -> None:
        """Book overshoot or unused energy for a live-tracked interval.

        This runs one interval late on purpose. A slow meter reports its first
        value after a boundary minutes into the next interval; only then can
        the counters be read at the boundary itself and not at the last report
        before it. Settlement, which runs seconds after the boundary, cannot
        wait that long.
        """
        shared_start = self._shared_track.value_at(record.start)
        shared_end = self._shared_track.value_at(record.end)
        house_start = house_counter_at(self._import_track, self._load_track, record.start)
        house_end = house_counter_at(self._import_track, self._load_track, record.end)
        load_start = self._load_track.value_at(record.start)
        load_end = self._load_track.value_at(record.end)
        if (
            shared_start is None
            or shared_end is None
            or house_start is None
            or house_end is None
            or load_start is None
            or load_end is None
        ):
            return
        shared_wh = record.shared_scale * max(shared_end - shared_start, 0.0)
        import_wh = max(house_end - house_start, 0.0) + max(load_end - load_start, 0.0)
        error_wh = self._settled_tracking_error_wh(
            unused_wh=max(shared_wh - import_wh, 0.0),
            potential_wh=shared_wh,
            import_wh=import_wh,
            owned_wh=record.owned_wh,
            min_start_wh=record.min_start_wh,
        )
        if error_wh < 0:
            self._cumulative_overshoot_wh += -error_wh
        elif error_wh > 0:
            self._cumulative_undershoot_wh += error_wh
        self._interval.previous_tracking_error_wh = error_wh
        self._persist_cumulative_stats()

    def _roll_interval(
        self, interval_id: str, interval_start: datetime, interval_end: datetime
    ) -> None:
        if not self._interval.previous_accounted:
            # The interval before the one ending now was never settled (its
            # sources were missing). Book its energy here so it is not lost.
            self._cumulative_mopped_up_wh += self._interval.previous_actual_wh
            self._persist_cumulative_stats()
        had_interval = self._interval.interval_id is not None
        pending = self._pending_live_record
        self._pending_live_record = None
        if pending is not None:
            self._review_live_interval(pending)
        ending_start = self._interval.interval_start
        ending_end = self._interval.interval_end
        if (
            self._interval.live_active
            and ending_start is not None
            and ending_end is not None
        ):
            self._pending_live_record = LiveIntervalRecord(
                start=ending_start.timestamp(),
                end=ending_end.timestamp(),
                shared_scale=self._live_shared_scale,
                owned_wh=self._interval.owned_measured_total_wh,
                min_start_wh=self._smallest_min_start_energy_wh(),
            )
        # Track mopped/overshoot against ALC-owned energy only.
        self._interval.previous_actual_wh = self._interval.owned_measured_total_wh
        self._interval.previous_measured_total_wh = self._interval.measured_total_wh
        self._interval.previous_target_wh = self._interval.interval_target_wh
        self._interval.previous_interval_id = self._interval.interval_id
        self._interval.previous_live_tracked = self._interval.live_active
        self._interval.previous_load_rows = (
            self._load_archive_rows() if had_interval else []
        )
        self._interval.previous_accounted = not had_interval
        self._interval.interval_id = interval_id
        self._interval.interval_start = interval_start
        self._interval.interval_end = interval_end
        self._interval.measured_total_wh = 0.0
        self._interval.owned_measured_total_wh = 0.0
        self._interval.interval_target_wh = 0.0
        self._interval.settlement_target_wh = 0.0
        self._interval.target_ready = False
        self._interval.handover_deadline = None
        self._interval.live_active = False
        for load in self._loads:
            load.interval_energy_wh = 0.0
            load.allocated_target_wh = 0.0
            load.scheduled_runtime_s = 0.0
            load.idle_latched_until_interval_id = None
            load.manually_excluded_until_interval_id = None
            load.accepting_power = False
            load.startup_probing = False
            # A stop that was only waiting for the minimum on-time still applies.
            if not (load.switch_is_on and load.owns_switch):
                load.pending_stop_after_min_on = False

    def _estimate_interval_capacity_wh(self, interval_end: datetime) -> float:
        remaining_seconds = max(0.0, (interval_end - dt_util.now()).total_seconds())
        capacity = 0.0
        for load in self._loads:
            if not self._is_load_available(load):
                continue
            p = load.estimated_power_w or load.measured_power_w
            if p <= 0:
                continue
            capacity += p * remaining_seconds / 3600.0
        return capacity

    def _is_load_available(self, load: ActiveLoadRuntime) -> bool:
        if not load.config.enabled:
            return False
        if not load.switch_available:
            return False
        if self._interval.interval_id and load.manually_excluded_until_interval_id == self._interval.interval_id:
            return False
        if self._interval.interval_id and load.idle_latched_until_interval_id == self._interval.interval_id:
            return False
        if load.idle_backoff_until is not None and dt_util.now() < load.idle_backoff_until:
            return False
        return True

    def _refresh_all_states(self) -> None:
        for load in self._loads:
            self._refresh_single_load_state(load)
            self._update_accepting_power(load)

    def _refresh_single_load_state(self, load: ActiveLoadRuntime) -> None:
        switch_state = self.hass.states.get(load.config.switch_entity_id)
        load.switch_available = switch_state is not None and switch_state.state not in ("unavailable", "unknown")
        load.switch_is_on = bool(switch_state and switch_state.state == "on")
        power_state = self.hass.states.get(load.config.power_sensor_entity_id)
        if power_state is None:
            load.measured_power_w = 0.0
            return
        power = parse_power_watts(power_state.state, power_state.attributes.get("unit_of_measurement"))
        load.measured_power_w = power if power is not None else 0.0

    def _update_accepting_power(self, load: ActiveLoadRuntime) -> None:
        threshold = float(self._opt(CONF_ACTIVE_LOAD_MIN_ACTIVE_POWER_W, DEFAULT_ACTIVE_LOAD_MIN_ACTIVE_POWER_W))
        idle_seconds = int(self._opt(CONF_ACTIVE_LOAD_IDLE_DETECTION_SECONDS, DEFAULT_ACTIVE_LOAD_IDLE_DETECTION_SECONDS))
        startup_grace = int(self._opt(CONF_ACTIVE_LOAD_STARTUP_GRACE_SECONDS, DEFAULT_ACTIVE_LOAD_STARTUP_GRACE_SECONDS))
        now = dt_util.now()

        if not load.switch_is_on:
            load.accepting_power = False
            load.below_threshold_since = None
            return

        if load.last_start_ts and (now - load.last_start_ts).total_seconds() < startup_grace:
            load.startup_probing = True
            load.accepting_power = False
            return
        load.startup_probing = False

        if load.measured_power_w > threshold:
            load.accepting_power = True
            load.below_threshold_since = None
            # It takes power again, so the next refusal starts a fresh backoff.
            load.idle_backoff_seconds = 0.0
            load.idle_backoff_until = None
            return

        if load.below_threshold_since is None:
            load.below_threshold_since = now
            return
        if (now - load.below_threshold_since).total_seconds() >= idle_seconds:
            load.accepting_power = False
            if (
                self._interval.interval_id
                and load.idle_latched_until_interval_id != self._interval.interval_id
            ):
                load.idle_latched_until_interval_id = self._interval.interval_id
                # A load that refuses power (a boiler at temperature) will most
                # likely refuse it at the next interval too. Probing it every
                # time wastes the short mop-up window and a relay cycle, so
                # leave it alone for a while, longer after each refusal.
                load.idle_backoff_seconds = min(
                    max(
                        load.idle_backoff_seconds * 2.0,
                        ACTIVE_LOAD_IDLE_BACKOFF_INITIAL_SECONDS,
                    ),
                    ACTIVE_LOAD_IDLE_BACKOFF_MAX_SECONDS,
                )
                load.idle_backoff_until = now + timedelta(
                    seconds=load.idle_backoff_seconds
                )

    @staticmethod
    def _is_non_boolean_switch_state(state: Any) -> bool:
        """Return True for missing/unavailable/unknown switch states."""
        if state is None:
            return True
        return state.state in ("unavailable", "unknown")

    def _mark_manual_switch_override(self, load: ActiveLoadRuntime) -> None:
        """Release ownership after a real external on/off override."""
        load.owns_switch = False
        self._persist_ownership()
        if self._interval.interval_id is not None:
            load.manually_excluded_until_interval_id = self._interval.interval_id

    @callback
    def _handle_switch_change(self, event: Any) -> None:
        entity_id = event.data.get("entity_id")
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        if new_state is None:
            return
        matched = next(
            (
                load
                for load in self._loads
                if load.config.switch_entity_id == entity_id
            ),
            None,
        )
        if matched is None:
            return
        context_id = getattr(new_state.context, "id", None)
        if context_id is not None and context_id == matched.last_integration_context_id:
            return

        # Device blips must not look like manual overrides: ALC would release
        # ownership and leave an orphaned ON switch it refuses to turn off.
        if self._is_non_boolean_switch_state(new_state):
            matched.switch_available = False
            return

        matched.switch_available = True
        new = new_state.state
        if new not in ("on", "off"):
            return

        old_unknown = self._is_non_boolean_switch_state(old_state)
        was_on = bool(old_state and old_state.state == "on")
        was_off = bool(old_state and old_state.state == "off")
        is_on = new == "on"
        now = dt_util.now()

        if is_on and (was_off or old_unknown):
            matched.last_start_ts = now
            matched.below_threshold_since = None
            matched.switch_is_on = True
            if matched.owns_switch:
                # Keep/reclaim ownership through unavailable→off→on restores.
                return
            self._mark_manual_switch_override(matched)
            return

        if not is_on and (was_on or old_unknown):
            matched.switch_is_on = False
            if old_unknown:
                # Offline recovery reported off; keep ownership if we still have it.
                return
            matched.last_stop_ts = now
            matched.startup_probing = False
            self._mark_manual_switch_override(matched)

    @callback
    def _handle_power_change(self, event: Any) -> None:
        entity_id = event.data.get("entity_id")
        new_state = event.data.get("new_state")
        if new_state is None:
            return
        matched = next(
            (
                load
                for load in self._loads
                if load.config.power_sensor_entity_id == entity_id
            ),
            None,
        )
        if matched is None:
            return
        parsed = parse_power_watts(new_state.state, new_state.attributes.get("unit_of_measurement"))
        matched.measured_power_w = parsed if parsed is not None and math.isfinite(parsed) and parsed >= 0 else 0.0
