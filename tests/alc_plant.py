"""A small simulated house for driving the active-load controller in tests.

The plant keeps the physical truth (what really flowed, second by second) apart
from what the sensors show, because the two differ in exactly the ways that
matter to the controller: counters report late and at their own rhythm.
"""
# ruff: noqa: E501

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.util import dt as dt_util

from custom_components.energy_sharing.active_loads import (
    ActiveLoadConfig,
    ActiveLoadController,
    LiveTrackingSources,
)
from custom_components.energy_sharing.helpers import (
    get_completed_interval,
    interval_id_from_boundaries,
)

IMPORT_ENTITY = "sensor.sim_import_total"
EXPORT_ENTITY = "sensor.sim_giver_export_total"
TICK_SECONDS = 5


class PlantManager:
    """Stands in for the integration manager."""

    def __init__(
        self,
        options: dict[str, Any] | None = None,
        *,
        share_pct: float = 7.0,
        live_sources: bool = True,
    ) -> None:
        self._options = options if options is not None else {}
        self.share_pct = share_pct
        self.live_sources = live_sources
        self.processing_delay = 10
        self.estimates: dict[str, float] = {}
        self.owned: list[str] = []
        self.stats = {"mopped_up_wh": 0.0, "overshoot_wh": 0.0, "undershoot_wh": 0.0}

    def get_option(self, key: str, default: Any = None) -> Any:
        return self._options.get(key, default)

    def notify_entities_update(self) -> None:
        return None

    def get_active_load_estimated_power_map(self) -> dict[str, float]:
        return dict(self.estimates)

    async def async_persist_active_load_estimated_power(
        self, switch_entity_id: str, power_w: float
    ) -> None:
        self.estimates[switch_entity_id] = power_w

    def get_active_load_cumulative_stats(self) -> dict[str, float]:
        return dict(self.stats)

    def update_active_load_cumulative_stats(self, **stats: float) -> None:
        self.stats = dict(stats)

    def get_active_load_owned_switches(self) -> list[str]:
        return list(self.owned)

    async def async_persist_active_load_owned_switches(
        self, switch_entity_ids: list[str]
    ) -> None:
        self.owned = sorted(switch_entity_ids)

    def get_live_tracking_sources(self) -> LiveTrackingSources | None:
        if not self.live_sources:
            return None
        return LiveTrackingSources(
            receiver_import_entity_id=IMPORT_ENTITY,
            shared_entity_id=EXPORT_ENTITY,
            shared_scale=self.share_pct / 100.0,
            sharing_paused=self.share_pct <= 0,
        )


@dataclass
class PlantLoad:
    switch_entity_id: str
    power_sensor_entity_id: str
    power_w: float
    # False models a boiler whose thermostat is satisfied: on, but drawing nothing.
    accepts_power: bool = True
    is_on: bool = False


@dataclass
class IntervalTruth:
    """What a utility meter would have settled for one interval."""

    start: datetime
    import_wh: float = 0.0
    shared_wh: float = 0.0
    load_wh: float = 0.0

    @property
    def unused_wh(self) -> float:
        return max(self.shared_wh - self.import_wh, 0.0)

    @property
    def overshoot_wh(self) -> float:
        """Load energy drawn beyond the share, i.e. bought from the grid."""
        return min(self.load_wh, max(self.import_wh - self.shared_wh, 0.0))

    @property
    def leftover_without_loads_wh(self) -> float:
        """Shared energy that would have gone unused had no load run."""
        return max(self.shared_wh - (self.import_wh - self.load_wh), 0.0)


@dataclass
class Plant:
    hass: HomeAssistant
    loads: list[PlantLoad]
    share_pct: float = 7.0
    interval_minutes: int = 15
    # Seconds between counter reports, as seen by Home Assistant.
    import_report_seconds: float = TICK_SECONDS
    export_report_seconds: float = TICK_SECONDS
    # Offset of the import report rhythm, so reports need not hit boundaries.
    import_report_offset: float = 0.0
    # True models a feed that stays silent while its counter does not move.
    export_reports_only_changes: bool = False
    import_wh: float = 5_000_000.0
    export_wh: float = 8_000_000.0
    calls: list[str] = field(default_factory=list)
    intervals: list[IntervalTruth] = field(default_factory=list)
    _next_import_report: datetime | None = None
    _next_export_report: datetime | None = None
    _snapshot: tuple[float, float] | None = None
    _last_export_written: float | None = None
    _registered: bool = False

    def setup(self, now: datetime) -> None:
        if not self._registered:
            self.hass.services.async_register("switch", "turn_on", self._handle_switch)
            self.hass.services.async_register("switch", "turn_off", self._handle_switch)
            self._registered = True
        for load in self.loads:
            self._write_load(load)
        self._next_import_report = now + timedelta(seconds=self.import_report_offset)
        self._next_export_report = now
        self.publish(now, force=True)

    async def _handle_switch(self, call: ServiceCall) -> None:
        entity_id = call.data["entity_id"]
        load = next(item for item in self.loads if item.switch_entity_id == entity_id)
        load.is_on = call.service == "turn_on"
        self.calls.append(
            f"{dt_util.now().strftime('%H:%M:%S')} {call.service} {entity_id}"
        )
        # Keep the caller's context: the controller recognises its own switch
        # changes by it and would otherwise treat them as a manual override.
        self._write_load(load, context=call.context)

    def _write_load(self, load: PlantLoad, context: Any = None) -> None:
        self.hass.states.async_set(
            load.switch_entity_id, "on" if load.is_on else "off", context=context
        )
        self.hass.states.async_set(
            load.power_sensor_entity_id,
            str(self._load_power(load)),
            {"unit_of_measurement": "W", "device_class": "power"},
        )

    @staticmethod
    def _load_power(load: PlantLoad) -> float:
        return load.power_w if load.is_on and load.accepts_power else 0.0

    def advance(self, now: datetime, seconds: float, base_w: float, export_w: float) -> None:
        """Let ``seconds`` of real flow happen, ending at ``now``."""
        load_w = sum(self._load_power(load) for load in self.loads)
        import_delta = (base_w + load_w) * seconds / 3600.0
        export_delta = export_w * seconds / 3600.0
        self.import_wh += import_delta
        self.export_wh += export_delta

        start = dt_util.as_local(now - timedelta(seconds=seconds))
        minute = (start.minute // self.interval_minutes) * self.interval_minutes
        interval_start = start.replace(minute=minute, second=0, microsecond=0)
        if not self.intervals or self.intervals[-1].start != interval_start:
            self.intervals.append(IntervalTruth(start=interval_start))
        truth = self.intervals[-1]
        truth.import_wh += import_delta
        truth.shared_wh += export_delta * self.share_pct / 100.0
        truth.load_wh += load_w * seconds / 3600.0

    def publish(self, now: datetime, *, force: bool = False) -> None:
        """Write the counters to Home Assistant when their next report is due."""
        assert self._next_import_report is not None
        assert self._next_export_report is not None
        if force or now >= self._next_import_report:
            self._write_counter(IMPORT_ENTITY, self.import_wh)
            while self._next_import_report <= now:
                self._next_import_report += timedelta(seconds=self.import_report_seconds)
        if force or now >= self._next_export_report:
            if not (
                self.export_reports_only_changes
                and not force
                and self.export_wh == self._last_export_written
            ):
                self._write_counter(EXPORT_ENTITY, self.export_wh)
                self._last_export_written = self.export_wh
            while self._next_export_report <= now:
                self._next_export_report += timedelta(seconds=self.export_report_seconds)

    def _write_counter(self, entity_id: str, value_wh: float) -> None:
        self.hass.states.async_set(
            entity_id,
            f"{value_wh / 1000.0:.4f}",
            {"unit_of_measurement": "kWh", "device_class": "energy"},
        )

    def settle(self, controller: ActiveLoadController, now: datetime) -> None:
        """Do what the manager does a few seconds after each boundary.

        It reads the counters as Home Assistant shows them at that moment, so a
        slow counter gives it the same stale picture the real manager gets.
        """
        import_kwh = float(self.hass.states.get(IMPORT_ENTITY).state)
        export_kwh = float(self.hass.states.get(EXPORT_ENTITY).state)
        previous = self._snapshot
        self._snapshot = (import_kwh, export_kwh)
        if previous is None:
            return
        interval_start, interval_end = get_completed_interval(now, self.interval_minutes)
        interval_id = interval_id_from_boundaries(interval_start, interval_end)
        receiver_import = import_kwh - previous[0]
        expected_shared = (export_kwh - previous[1]) * self.share_pct / 100.0
        controller.notify_processed_interval(
            max(expected_shared - receiver_import, 0.0),
            shared_energy_kwh=expected_shared,
            expected_shared_kwh=expected_shared,
            receiver_import_kwh=receiver_import,
            active_load_kwh=controller.get_interval_owned_measured_kwh(interval_id),
            sharing_paused=self.share_pct <= 0,
        )


def boiler(name: str, power_w: float, *, accepts_power: bool = True) -> PlantLoad:
    return PlantLoad(
        switch_entity_id=f"switch.{name}",
        power_sensor_entity_id=f"sensor.{name}_power",
        power_w=power_w,
        accepts_power=accepts_power,
    )


def make_controller(
    hass: HomeAssistant,
    manager: PlantManager,
    plant: Plant,
) -> ActiveLoadController:
    for load in plant.loads:
        manager.estimates.setdefault(load.switch_entity_id, load.power_w)
    controller = ActiveLoadController(
        hass,
        manager,
        [
            ActiveLoadConfig(
                switch_entity_id=load.switch_entity_id,
                power_sensor_entity_id=load.power_sensor_entity_id,
                priority=index,
            )
            for index, load in enumerate(plant.loads)
        ],
        plant.interval_minutes,
    )
    controller._subscribe_entities()  # noqa: SLF001
    return controller


async def run_plant(
    hass: HomeAssistant,
    clock: Any,
    controller: ActiveLoadController,
    plant: Plant,
    *,
    start: datetime,
    end: datetime,
    profile: Callable[[datetime], tuple[float, float]],
    settle: bool = True,
) -> None:
    """Step the house and the controller in control ticks from start to end.

    ``profile`` gives (house base load W, giver export W) for a moment.
    """
    now = start
    interval_seconds = plant.interval_minutes * 60
    settle_delay = PlantManager().processing_delay
    while now < end:
        now += timedelta(seconds=TICK_SECONDS)
        clock.move_to(now)
        base_w, export_w = profile(now)
        plant.advance(now, TICK_SECONDS, base_w, export_w)
        plant.publish(now)
        into_interval = (
            dt_util.as_local(now).minute * 60 + dt_util.as_local(now).second
        ) % interval_seconds
        if settle and into_interval == settle_delay:
            plant.settle(controller, now)
        controller._integrate_energy()  # noqa: SLF001
        await controller._apply_control()  # noqa: SLF001
        await hass.async_block_till_done()
