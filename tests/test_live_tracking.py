"""Tests for following the counters inside the running interval."""
# ruff: noqa: E501

from __future__ import annotations

from collections.abc import Callable, Generator
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from alc_plant import (
    IntervalTruth,
    Plant,
    PlantLoad,
    PlantManager,
    boiler,
    make_controller,
    run_plant,
)
from freezegun import freeze_time
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.energy_sharing.active_loads import (
    ActiveLoadController,
    CounterTrack,
    compute_live_budget,
    house_counter_at,
)
from custom_components.energy_sharing.const import CONF_ACTIVE_LOAD_LIVE_TRACKING

LJ = ZoneInfo("Europe/Ljubljana")
START = datetime(2027, 4, 10, 11, 43, 0, tzinfo=LJ)
# 7% of a 1.5 kW export is 105 W, 26.25 Wh per interval; a 40 W house takes
# 10 Wh of it and leaves 16.25 Wh - a little more than a 2 kW boiler's
# 25-second minimum run (14.5 Wh).
STEADY: Callable[[datetime], tuple[float, float]] = lambda _now: (40.0, 1500.0)  # noqa: E731


@pytest.fixture(autouse=True)
def _ljubljana_default_timezone() -> Generator[None]:
    dt_util.set_default_time_zone(LJ)
    yield
    dt_util.set_default_time_zone(dt_util.UTC)


async def _simulate(
    hass: HomeAssistant,
    *,
    profile: Callable[[datetime], tuple[float, float]] = STEADY,
    live: bool = True,
    minutes: int = 47,
    share_pct: float = 7.0,
    loads: list[PlantLoad] | None = None,
    options: dict | None = None,
    **plant_kwargs: float | bool,
) -> tuple[Plant, ActiveLoadController, PlantManager]:
    with freeze_time(START) as clock:
        manager = PlantManager(options, share_pct=share_pct, live_sources=live)
        plant = Plant(
            hass,
            loads or [boiler("boiler", 2086.0), boiler("kitchen", 2211.0)],
            share_pct=share_pct,
            **plant_kwargs,
        )
        plant.setup(START)
        controller = make_controller(hass, manager, plant)
        await run_plant(
            hass,
            clock,
            controller,
            plant,
            start=START,
            end=START + timedelta(minutes=minutes),
            profile=profile,
        )
    return plant, controller, manager


def _interval(plant: Plant, hhmm: str) -> IntervalTruth:
    return next(item for item in plant.intervals if item.start.strftime("%H:%M") == hhmm)


def _calls_in(plant: Plant, hhmm_from: str, hhmm_to: str) -> list[str]:
    return [call for call in plant.calls if hhmm_from <= call[:5] < hhmm_to]


# ------------------------------------------------------------ CounterTrack


def test_counter_track_interpolates_between_readings() -> None:
    track = CounterTrack()
    track.add(100.0, 1000.0)
    track.add(200.0, 1100.0)
    assert track.value_at(99.0) is None
    assert track.value_at(100.0) == pytest.approx(1000.0)
    assert track.value_at(150.0) == pytest.approx(1050.0)
    # After the last reading the value stays flat: no guessing ahead.
    assert track.value_at(500.0) == pytest.approx(1100.0)
    assert track.latest == (200.0, 1100.0)
    assert track.bracket(150.0) == (100.0, 1000.0, 200.0, 1100.0)
    assert track.bracket(900.0) == (200.0, 1100.0, 200.0, 1100.0)


def test_counter_track_ignores_repeats_and_restarts_after_a_reset() -> None:
    track = CounterTrack()
    track.add(100.0, 1000.0)
    track.add(100.0, 1005.0)  # same report seen again on the next poll
    assert len(track) == 1
    track.add(160.0, 1000.0)  # unchanged value, but a new report: kept
    assert len(track) == 2
    track.add(220.0, 12.0)  # counter restarted
    assert len(track) == 1
    assert track.value_at(160.0) is None


def test_counter_track_keeps_one_reading_beyond_its_horizon() -> None:
    track = CounterTrack(horizon_seconds=100.0)
    for index in range(10):
        track.add(index * 50.0, index * 10.0)
    # The reading at the edge of the horizon (350) stays, so the whole
    # horizon can still be interpolated; everything older is dropped.
    assert len(track) == 3
    assert track.value_at(375.0) == pytest.approx(75.0)
    assert track.value_at(349.0) is None


def test_typical_gap_ignores_one_long_quiet_spell() -> None:
    track = CounterTrack()
    track.add(0.0, 0.0)
    track.add(10.0, 1.0)
    assert track.typical_gap_seconds() is None
    track.add(2000.0, 2.0)  # a feed that only reports changes, after a pause
    track.add(2010.0, 3.0)
    assert track.typical_gap_seconds() == pytest.approx(10.0)


def test_house_counter_takes_a_load_run_out_before_interpolating() -> None:
    # A slow meter: readings six minutes apart. A 2 kW load runs for 30 s just
    # before the boundary at t=300 and draws 16.7 Wh; the house draws 40 W.
    import_track = CounterTrack()
    load_track = CounterTrack()
    import_track.add(47.0, 0.0)
    import_track.add(407.0, 4.0 + 16.7)
    load_track.add(0.0, 0.0)
    load_track.add(265.0, 0.0)
    load_track.add(295.0, 16.7)
    load_track.add(600.0, 16.7)
    house_at_boundary = house_counter_at(import_track, load_track, 300.0)
    assert house_at_boundary == pytest.approx(4.0 * (300 - 47) / 360, abs=0.01)
    # Raw interpolation would have carried 5 Wh of the run into the next interval.
    assert import_track.value_at(300.0) - 16.7 < house_at_boundary - 4.0


# -------------------------------------------------------- compute_live_budget


def _tracks(
    *,
    until: float,
    import_w: float,
    shared_w: float,
    import_step: float = 5.0,
    shared_step: float = 5.0,
    since: float = -600.0,
) -> tuple[CounterTrack, CounterTrack, CounterTrack]:
    import_track, shared_track, load_track = CounterTrack(), CounterTrack(), CounterTrack()
    moment = since
    while moment <= until:
        load_track.add(moment, 0.0)
        moment += 5.0
    for track, watts, step in (
        (import_track, import_w, import_step),
        (shared_track, shared_w, shared_step),
    ):
        moment = since
        while moment <= until:
            track.add(moment, (moment - since) * watts / 3600.0)
            moment += step
    return import_track, shared_track, load_track


def _budget(now: float, tracks: tuple[CounterTrack, CounterTrack, CounterTrack], **kwargs: float):
    import_track, shared_track, load_track = tracks
    return compute_live_budget(
        now=now,
        interval_start=0.0,
        interval_end=900.0,
        import_track=import_track,
        shared_track=shared_track,
        load_track=load_track,
        shared_scale=kwargs.get("shared_scale", 1.0),
        load_energy_in_interval_wh=kwargs.get("load_wh", 0.0),
        min_silence_seconds=90.0,
    )


def test_budget_projects_both_sides_to_the_end_of_the_interval() -> None:
    budget = _budget(600.0, _tracks(until=600.0, import_w=40.0, shared_w=105.0))
    assert budget.ok
    assert budget.shared_so_far_wh == pytest.approx(105.0 * 600 / 3600)
    assert budget.shared_projected_wh == pytest.approx(26.25)
    assert budget.base_projected_wh == pytest.approx(10.0)
    assert budget.leftover_wh == pytest.approx(16.25)


def test_budget_subtracts_what_the_loads_already_took() -> None:
    budget = _budget(600.0, _tracks(until=600.0, import_w=40.0, shared_w=105.0), load_wh=10.0)
    assert budget.leftover_wh == pytest.approx(6.25)


def test_budget_applies_the_share_percentage_to_the_giver_export() -> None:
    budget = _budget(
        600.0, _tracks(until=600.0, import_w=40.0, shared_w=1500.0), shared_scale=0.07
    )
    assert budget.shared_projected_wh == pytest.approx(26.25)


def test_budget_accepts_a_meter_that_reports_every_six_minutes() -> None:
    tracks = _tracks(until=587.0, import_w=40.0, shared_w=105.0, import_step=360.0, since=-853.0)
    budget = _budget(850.0, tracks)
    assert budget.ok
    assert budget.import_age_s == pytest.approx(850.0 - 587.0)
    assert budget.base_projected_wh == pytest.approx(10.0, abs=0.01)


def test_budget_refuses_feeds_too_slow_to_steer_inside_an_interval() -> None:
    slow_import = _tracks(until=600.0, import_w=40.0, shared_w=105.0, import_step=900.0, since=-2100.0)
    assert _budget(850.0, slow_import).reason == "import_feed_too_slow"
    slow_shared = _tracks(until=600.0, import_w=40.0, shared_w=105.0, shared_step=900.0, since=-2100.0)
    assert _budget(600.0, slow_shared).reason == "shared_feed_too_slow"


def test_budget_refuses_a_stale_import_reading() -> None:
    # A quiet import counter must not be read as "nothing imported".
    budget = _budget(800.0, _tracks(until=600.0, import_w=40.0, shared_w=105.0))
    assert not budget.ok
    assert budget.reason == "import_reading_stale"


def test_budget_counts_no_further_shared_energy_from_a_feed_gone_quiet() -> None:
    import_track, _unused, load_track = _tracks(until=800.0, import_w=40.0, shared_w=105.0)
    _unused, shared_track, _unused2 = _tracks(until=300.0, import_w=40.0, shared_w=105.0)
    budget = _budget(800.0, (import_track, shared_track, load_track))
    assert budget.ok
    # 300 s measured plus the 90 s the feed is allowed to stay quiet, not 900 s.
    assert budget.shared_projected_wh == pytest.approx(105.0 * 390 / 3600)
    assert budget.leftover_wh < 2.0


def test_budget_needs_a_reading_from_before_the_interval_started() -> None:
    tracks = _tracks(until=600.0, import_w=40.0, shared_w=105.0, since=120.0)
    assert _budget(600.0, tracks).reason == "no_reading_at_interval_start"


# ------------------------------------------------------------- controller


async def test_load_runs_once_at_the_end_of_each_interval(hass: HomeAssistant) -> None:
    plant, controller, _manager = await _simulate(hass)
    assert controller.get_snapshot()["live_tracking_active"] is True
    for hhmm, next_hhmm in (("11:45", "12:00"), ("12:00", "12:15"), ("12:15", "12:30")):
        calls = _calls_in(plant, hhmm, next_hhmm)
        assert [call.split()[1] for call in calls] == ["turn_on", "turn_off"]
        # Started in the last minute, when the leftover is all but known.
        last_minute = (
            datetime.strptime(next_hhmm, "%H:%M") - timedelta(minutes=1)
        ).strftime("%H:%M")
        assert calls[0].startswith(last_minute)
        truth = _interval(plant, hhmm)
        assert truth.leftover_without_loads_wh == pytest.approx(16.25, abs=0.1)
        assert truth.unused_wh < 3.0
        assert truth.overshoot_wh == pytest.approx(0.0)


async def test_house_load_appearing_mid_interval_cancels_the_run(
    hass: HomeAssistant,
) -> None:
    def kettle(now: datetime) -> tuple[float, float]:
        local = dt_util.as_local(now)
        boiling = local.hour == 12 and 23 <= local.minute < 26
        return (2040.0 if boiling else 40.0, 1500.0)

    live_plant, _controller, _manager = await _simulate(hass, profile=kettle)
    assert _calls_in(live_plant, "12:15", "12:30") == []
    assert _interval(live_plant, "12:15").overshoot_wh == pytest.approx(0.0)

    # The settled prediction cannot know about the kettle: it commits its run
    # at the start of the interval and the energy ends up bought from the grid.
    legacy_plant, _controller, _manager = await _simulate(hass, profile=kettle, live=False)
    assert _interval(legacy_plant, "12:15").overshoot_wh > 10.0


async def test_giver_stopping_mid_interval_cancels_the_run(hass: HomeAssistant) -> None:
    def export_stops(now: datetime) -> tuple[float, float]:
        local = dt_util.as_local(now)
        stopped = (local.hour, local.minute) >= (12, 20)
        return (40.0, 0.0 if stopped else 1500.0)

    plant, _controller, _manager = await _simulate(
        hass, profile=export_stops, export_reports_only_changes=True
    )
    assert _calls_in(plant, "12:15", "12:30") == []
    truth = _interval(plant, "12:15")
    assert truth.load_wh == pytest.approx(0.0)
    assert truth.unused_wh == pytest.approx(0.0)


async def test_meter_reporting_every_six_minutes_still_steers_every_interval(
    hass: HomeAssistant,
) -> None:
    plant, controller, manager = await _simulate(
        hass, minutes=77, import_report_seconds=360, import_report_offset=47
    )
    assert controller.get_snapshot()["live_tracking_active"] is True
    for hhmm in ("12:00", "12:15", "12:30", "12:45"):
        truth = _interval(plant, hhmm)
        assert truth.unused_wh < 3.0
        assert truth.overshoot_wh == pytest.approx(0.0)
    # Booked from the controller's own boundary readings, not from the stale
    # values settlement sees: about 1.75 Wh left in each reviewed interval.
    assert manager.stats["overshoot_wh"] == pytest.approx(0.0, abs=0.5)
    assert manager.stats["undershoot_wh"] == pytest.approx(4 * 1.76, abs=1.5)

    # The same house on the settled prediction manages only every other interval.
    legacy_plant, _controller, _manager = await _simulate(
        hass, live=False, minutes=77, import_report_seconds=360, import_report_offset=47
    )
    unused = [_interval(legacy_plant, hhmm).unused_wh for hhmm in ("12:00", "12:15", "12:30", "12:45")]
    assert sum(1 for value in unused if value > 10.0) >= 2


async def test_feed_too_slow_for_live_tracking_falls_back_to_the_prediction(
    hass: HomeAssistant,
) -> None:
    # A meter that reports once per interval, on the boundary: fine for
    # settlement, useless for steering inside the interval.
    plant, controller, _manager = await _simulate(
        hass, minutes=77, import_report_seconds=900, import_report_offset=120
    )
    snapshot = controller.get_snapshot()
    assert snapshot["live_tracking_active"] is False
    assert snapshot["live_budget"]["reason"] == "import_feed_too_slow"
    # Once the feed's rhythm is known, the settled prediction runs the load
    # instead, at the start of an interval.
    starts = [call for call in plant.calls if "turn_on" in call and call[:5] >= "12:15"]
    assert starts
    assert all(call[3:5] in ("00", "15", "30", "45") for call in starts)


async def test_live_tracking_can_be_switched_off(hass: HomeAssistant) -> None:
    plant, controller, _manager = await _simulate(
        hass, options={CONF_ACTIVE_LOAD_LIVE_TRACKING: False}
    )
    snapshot = controller.get_snapshot()
    assert snapshot["live_tracking_enabled"] is False
    assert snapshot["live_tracking_active"] is False
    starts = [call for call in plant.calls if "turn_on" in call]
    assert starts
    assert all(call[3:5] in ("00", "15", "30", "45") for call in starts)


async def test_large_share_keeps_the_load_on_across_boundaries(
    hass: HomeAssistant,
) -> None:
    plant, controller, _manager = await _simulate(
        hass,
        profile=lambda _now: (100.0, 2500.0),
        share_pct=100.0,
        loads=[boiler("boiler", 2000.0)],
    )
    assert controller.get_snapshot()["live_tracking_active"] is True
    # 600 Wh of leftover per interval is more than the boiler can take, so it
    # starts at the first boundary and is never switched in between.
    assert [call.split()[1] for call in plant.calls] == ["turn_on"]
    assert plant.calls[0].startswith("11:45:0")


async def test_second_load_joins_when_the_first_cannot_take_it_all(
    hass: HomeAssistant,
) -> None:
    plant, _controller, _manager = await _simulate(
        hass,
        profile=lambda _now: (100.0, 3500.0),
        share_pct=100.0,
        loads=[boiler("boiler", 2000.0), boiler("kitchen", 1000.0)],
    )
    truth = _interval(plant, "12:00")
    # 875 Wh shared, 25 Wh house: 850 Wh left; the first boiler alone takes 500.
    assert truth.load_wh > 700.0
    assert truth.overshoot_wh == pytest.approx(0.0)
    assert any("turn_on switch.kitchen" in call for call in plant.calls)


async def test_paused_sharing_runs_nothing(hass: HomeAssistant) -> None:
    plant, controller, _manager = await _simulate(hass, share_pct=0.0)
    assert plant.calls == []
    assert controller.get_snapshot()["target_wh"] == pytest.approx(0.0)
