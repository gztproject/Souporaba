"""Regression tests for defects found in the pre-season review."""
# ruff: noqa: E501

from __future__ import annotations

from collections.abc import Generator
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from alc_plant import Plant, PlantManager, boiler, make_controller, run_plant
from freezegun import freeze_time
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.energy_sharing.active_loads import (
    ActiveLoadConfig,
    ActiveLoadController,
)
from custom_components.energy_sharing.const import (
    ACTIVE_LOAD_IDLE_BACKOFF_INITIAL_SECONDS,
    CONF_ACTIVE_LOAD_CONTROL_ENABLED,
    MAX_PROCESSING_DELAY,
)
from custom_components.energy_sharing.helpers import (
    get_completed_interval,
    get_current_interval,
    interval_id_from_boundaries,
)
from custom_components.energy_sharing.manager import EnergySharingManager
from custom_components.energy_sharing.models import StorageData
from custom_components.energy_sharing.sensor import STATUS_SENSORS

LJ = ZoneInfo("Europe/Ljubljana")


@pytest.fixture(autouse=True)
def _ljubljana_default_timezone() -> Generator[None]:
    dt_util.set_default_time_zone(LJ)
    yield
    dt_util.set_default_time_zone(dt_util.UTC)


def _legacy_manager(options: dict | None = None) -> PlantManager:
    """A manager without live counters: the settled prediction drives control."""
    return PlantManager(options, live_sources=False)


def _steady(base_w: float, export_w: float):
    return lambda _now: (base_w, export_w)


# ------------------------------------------------------------- scheduling


@pytest.mark.parametrize("delay", [60, 90, MAX_PROCESSING_DELAY])
def test_next_run_before_midnight_accepts_long_processing_delay(delay: int) -> None:
    # The options form allows delays up to 300 s; building the run time with
    # replace(second=delay) raised ValueError for the last interval of the day.
    fake = SimpleNamespace(interval_minutes=15, processing_delay=delay)
    now = datetime(2027, 4, 10, 23, 50, tzinfo=LJ)
    next_run = EnergySharingManager._calculate_next_run(fake, now)  # noqa: SLF001
    assert next_run == datetime(2027, 4, 11, 0, 0, tzinfo=LJ) + timedelta(seconds=delay)


def test_next_run_does_not_skip_the_repeated_hour_in_autumn() -> None:
    fake = SimpleNamespace(interval_minutes=15, processing_delay=10)
    # 02:45:10 CEST on the night the clock goes back; 02:00 comes round again.
    now = datetime(2027, 10, 31, 0, 45, 10, tzinfo=dt_util.UTC)
    next_run = EnergySharingManager._calculate_next_run(fake, now)  # noqa: SLF001
    assert next_run == datetime(2027, 10, 31, 1, 0, 10, tzinfo=dt_util.UTC)


@pytest.mark.parametrize(
    "first",
    [
        datetime(2027, 3, 28, 0, 0, 10, tzinfo=dt_util.UTC),  # spring forward
        datetime(2027, 10, 31, 0, 0, 10, tzinfo=dt_util.UTC),  # fall back
    ],
)
def test_interval_ids_stay_ordered_and_15_minutes_long_across_clock_changes(
    first: datetime,
) -> None:
    previous_id: str | None = None
    moment = first
    for _ in range(12):
        start, end = get_completed_interval(moment, 15)
        assert dt_util.as_utc(end) - dt_util.as_utc(start) == timedelta(minutes=15)
        current_start, current_end = get_current_interval(moment, 15)
        assert dt_util.as_utc(current_start) == dt_util.as_utc(end)
        assert dt_util.as_utc(current_end) - dt_util.as_utc(current_start) == timedelta(minutes=15)
        interval_id = interval_id_from_boundaries(start, end)
        if previous_id is not None:
            # Settlement drops an interval whose id sorts before the last one.
            assert interval_id > previous_id
        previous_id = interval_id
        moment += timedelta(minutes=15)


# ------------------------------------------------------------- lifecycle


async def test_first_load_added_through_options_is_controlled(
    hass: HomeAssistant,
) -> None:
    manager = _legacy_manager()
    controller = ActiveLoadController(hass, manager, [], 15)
    hass.states.async_set("switch.boiler", "off")
    hass.states.async_set("sensor.boiler_power", "0", {"unit_of_measurement": "W"})
    try:
        controller.update_configuration(
            [
                ActiveLoadConfig(
                    switch_entity_id="switch.boiler",
                    power_sensor_entity_id="sensor.boiler_power",
                    priority=0,
                )
            ],
            15,
        )
        assert controller._tick_unsub is not None  # noqa: SLF001
    finally:
        await controller.async_unload()


async def test_restart_switches_off_a_load_left_on_by_the_previous_run(
    hass: HomeAssistant,
) -> None:
    start = datetime(2027, 4, 10, 12, 0, 10, tzinfo=LJ)
    with freeze_time(start) as clock:
        manager = _legacy_manager()
        plant = Plant(hass, [boiler("boiler", 2000.0)])
        plant.setup(start)
        first = make_controller(hass, manager, plant)
        first.notify_processed_interval(
            0.4,
            shared_energy_kwh=0.4,
            expected_shared_kwh=0.4,
            receiver_import_kwh=0.0,
            active_load_kwh=0.0,
        )
        await first._apply_control()  # noqa: SLF001
        await hass.async_block_till_done()
        assert hass.states.get("switch.boiler").state == "on"
        assert manager.owned == ["switch.boiler"]

        # Home Assistant dies without unloading the entry; a new controller
        # starts with the switch still on and no target for it.
        for unsub in first._state_unsubs:  # noqa: SLF001
            unsub()
        second = make_controller(hass, manager, plant)
        clock.move_to(start + timedelta(seconds=30))
        await second._apply_control()  # noqa: SLF001
        await hass.async_block_till_done()
        assert hass.states.get("switch.boiler").state == "off"
        assert manager.owned == []
        assert [call.split()[1] for call in plant.calls] == ["turn_on", "turn_off"]


async def test_shutdown_releases_owned_loads(hass: HomeAssistant) -> None:
    start = datetime(2027, 4, 10, 12, 0, 10, tzinfo=LJ)
    with freeze_time(start):
        manager = _legacy_manager()
        plant = Plant(hass, [boiler("boiler", 2000.0)])
        plant.setup(start)
        controller = make_controller(hass, manager, plant)
        controller.notify_processed_interval(
            0.4,
            shared_energy_kwh=0.4,
            expected_shared_kwh=0.4,
            receiver_import_kwh=0.0,
            active_load_kwh=0.0,
        )
        await controller._apply_control()  # noqa: SLF001
        await hass.async_block_till_done()
        assert hass.states.get("switch.boiler").state == "on"

        await controller.async_release_owned_loads("shutdown")
        await hass.async_block_till_done()
        assert hass.states.get("switch.boiler").state == "off"
        assert manager.owned == []


async def test_disabling_control_hands_back_running_loads_switched_off(
    hass: HomeAssistant,
) -> None:
    start = datetime(2027, 4, 10, 12, 0, 10, tzinfo=LJ)
    with freeze_time(start) as clock:
        options: dict = {}
        manager = _legacy_manager(options)
        plant = Plant(hass, [boiler("boiler", 2000.0)])
        plant.setup(start)
        controller = make_controller(hass, manager, plant)
        controller.notify_processed_interval(
            0.4,
            shared_energy_kwh=0.4,
            expected_shared_kwh=0.4,
            receiver_import_kwh=0.0,
            active_load_kwh=0.0,
        )
        await controller._apply_control()  # noqa: SLF001
        await hass.async_block_till_done()
        assert hass.states.get("switch.boiler").state == "on"

        options[CONF_ACTIVE_LOAD_CONTROL_ENABLED] = False
        clock.move_to(start + timedelta(seconds=5))
        await controller._apply_control()  # noqa: SLF001
        await hass.async_block_till_done()
        assert hass.states.get("switch.boiler").state == "off"
        assert controller._loads[0].owns_switch is False  # noqa: SLF001


def test_owned_switches_survive_a_storage_round_trip() -> None:
    data = StorageData()
    data.active_load_owned_switches = ["switch.boiler"]
    restored = StorageData.from_dict(data.to_dict())
    assert restored.active_load_owned_switches == ["switch.boiler"]
    # Storage written before this field existed loads as "nothing owned".
    legacy = data.to_dict()
    legacy.pop("active_load_owned_switches")
    assert StorageData.from_dict(legacy).active_load_owned_switches == []


# ------------------------------------------------------------- prediction


@freeze_time("2027-04-10 12:00:10+02:00")
async def test_interval_without_shared_energy_clears_the_target(
    hass: HomeAssistant,
) -> None:
    manager = _legacy_manager()
    plant = Plant(hass, [boiler("boiler", 2000.0)])
    plant.setup(dt_util.now())
    controller = make_controller(hass, manager, plant)
    for _ in range(4):
        controller.notify_processed_interval(
            0.10,
            shared_energy_kwh=0.15,
            expected_shared_kwh=0.15,
            receiver_import_kwh=0.05,
            active_load_kwh=0.0,
        )
    assert controller.get_snapshot()["target_wh"] == pytest.approx(100.0)

    # The giver stops exporting. The old samples used to be projected forward
    # for as long as that lasted, and the loads ran on grid energy.
    for _ in range(3):
        controller.notify_processed_interval(
            0.0,
            shared_energy_kwh=0.0,
            expected_shared_kwh=0.0,
            receiver_import_kwh=0.15,
            active_load_kwh=0.10,
        )
        snapshot = controller.get_snapshot()
        assert snapshot["target_wh"] == pytest.approx(0.0)
        assert snapshot["prediction_sample_count"] == 0


@freeze_time("2027-04-10 12:00:10+02:00")
async def test_settlement_spanning_missed_intervals_does_not_inflate_the_target(
    hass: HomeAssistant,
) -> None:
    manager = _legacy_manager()
    plant = Plant(hass, [boiler("boiler", 2000.0)])
    plant.setup(dt_util.now())
    controller = make_controller(hass, manager, plant)
    for _ in range(4):
        controller.notify_processed_interval(
            0.05,
            shared_energy_kwh=0.10,
            expected_shared_kwh=0.10,
            receiver_import_kwh=0.05,
            active_load_kwh=0.0,
        )
    assert controller.get_snapshot()["target_wh"] == pytest.approx(50.0)

    # Three intervals arrive as one delta after a gap: three times the energy,
    # but still about 50 Wh of leftover per interval.
    controller.notify_processed_interval(
        0.15,
        shared_energy_kwh=0.30,
        expected_shared_kwh=0.30,
        receiver_import_kwh=0.15,
        active_load_kwh=0.0,
        missed_intervals=2,
    )
    snapshot = controller.get_snapshot()
    assert snapshot["target_wh"] == pytest.approx(0.0)
    assert snapshot["prediction_sample_count"] == 0


# ------------------------------------------------------- interval boundary


async def test_running_load_is_not_cycled_at_the_interval_boundary(
    hass: HomeAssistant,
) -> None:
    start = datetime(2027, 4, 10, 12, 0, 10, tzinfo=LJ)
    with freeze_time(start) as clock:
        manager = _legacy_manager()
        # A big share: 100% of 2.4 kW keeps one 2 kW boiler busy all interval.
        plant = Plant(hass, [boiler("boiler", 2000.0)], share_pct=100.0)
        plant.setup(start)
        controller = make_controller(hass, manager, plant)
        controller.notify_processed_interval(
            0.6,
            shared_energy_kwh=0.6,
            expected_shared_kwh=0.6,
            receiver_import_kwh=0.0,
            active_load_kwh=0.0,
        )
        plant.settle(controller, start)  # take the first counter snapshot
        await run_plant(
            hass,
            clock,
            controller,
            plant,
            start=start,
            end=datetime(2027, 4, 10, 12, 17, 0, tzinfo=LJ),
            profile=_steady(0.0, 2400.0),
        )
    # One start at 12:00 and nothing at 12:15: the load ran straight through.
    assert [call.split()[1] for call in plant.calls] == ["turn_on"]


async def test_load_stops_when_no_target_arrives_after_the_boundary(
    hass: HomeAssistant,
) -> None:
    start = datetime(2027, 4, 10, 12, 0, 10, tzinfo=LJ)
    with freeze_time(start) as clock:
        manager = _legacy_manager()
        plant = Plant(hass, [boiler("boiler", 2000.0)], share_pct=100.0)
        plant.setup(start)
        controller = make_controller(hass, manager, plant)
        controller.notify_processed_interval(
            0.6,
            shared_energy_kwh=0.6,
            expected_shared_kwh=0.6,
            receiver_import_kwh=0.0,
            active_load_kwh=0.0,
        )
        # Settlement never reports again (its sources went missing).
        await run_plant(
            hass,
            clock,
            controller,
            plant,
            start=start,
            end=datetime(2027, 4, 10, 12, 17, 0, tzinfo=LJ),
            profile=_steady(0.0, 2400.0),
            settle=False,
        )
    assert [call.split()[1] for call in plant.calls] == ["turn_on", "turn_off"]
    stop_time = plant.calls[-1].split()[0]
    assert "12:15:25" <= stop_time <= "12:15:35"
    # The energy of the interval that was never settled is still booked.
    assert manager.stats["mopped_up_wh"] == pytest.approx(0.0)
    with freeze_time(datetime(2027, 4, 10, 12, 30, 5, tzinfo=LJ)):
        controller._integrate_energy()  # noqa: SLF001
    assert manager.stats["mopped_up_wh"] > 400.0


async def test_settlement_reads_the_interval_that_ended_after_the_roll(
    hass: HomeAssistant,
) -> None:
    start = datetime(2027, 4, 10, 12, 0, 10, tzinfo=LJ)
    with freeze_time(start) as clock:
        manager = _legacy_manager()
        plant = Plant(hass, [boiler("boiler", 2000.0)], share_pct=100.0)
        plant.setup(start)
        controller = make_controller(hass, manager, plant)
        controller.notify_processed_interval(
            0.6,
            shared_energy_kwh=0.6,
            expected_shared_kwh=0.6,
            receiver_import_kwh=0.0,
            active_load_kwh=0.0,
        )
        await run_plant(
            hass,
            clock,
            controller,
            plant,
            start=start,
            end=datetime(2027, 4, 10, 12, 15, 5, tzinfo=LJ),
            profile=_steady(0.0, 2400.0),
            settle=False,
        )
        ended = interval_id_from_boundaries(
            datetime(2027, 4, 10, 12, 0, tzinfo=LJ),
            datetime(2027, 4, 10, 12, 15, tzinfo=LJ),
        )
        # The controller is already in 12:15-12:30, yet settlement, which runs
        # ten seconds after the boundary, still gets the 12:00-12:15 energy.
        assert controller.get_snapshot()["interval_id"] != ended
        measured = controller.get_interval_measured_kwh(ended)
        assert measured == pytest.approx(2000.0 * 885 / 3600 / 1000, rel=0.02)
        assert controller.get_interval_owned_measured_kwh(ended) == pytest.approx(measured)
        archived = controller.get_interval_archive_snapshot(ended)
        assert archived is not None
        assert archived["loads"][0]["energy_wh"] == pytest.approx(measured * 1000)


# ------------------------------------------------------------ idle loads


async def test_load_that_takes_no_power_is_left_alone_for_a_while(
    hass: HomeAssistant,
) -> None:
    start = datetime(2027, 4, 10, 12, 0, 10, tzinfo=LJ)
    with freeze_time(start) as clock:
        manager = _legacy_manager()
        full_tank = boiler("boiler", 2000.0, accepts_power=False)
        plant = Plant(hass, [full_tank], share_pct=100.0)
        plant.setup(start)
        controller = make_controller(hass, manager, plant)
        controller.notify_processed_interval(
            0.6,
            shared_energy_kwh=0.6,
            expected_shared_kwh=0.6,
            receiver_import_kwh=0.0,
            active_load_kwh=0.0,
        )
        plant.settle(controller, start)
        await run_plant(
            hass,
            clock,
            controller,
            plant,
            start=start,
            end=datetime(2027, 4, 10, 12, 29, 0, tzinfo=LJ),
            profile=_steady(0.0, 2400.0),
        )
        # Probed once at 12:00, found idle, and not probed again at 12:15.
        assert [call.split()[1] for call in plant.calls] == ["turn_on", "turn_off"]
        load = controller._loads[0]  # noqa: SLF001
        assert load.idle_backoff_seconds == ACTIVE_LOAD_IDLE_BACKOFF_INITIAL_SECONDS
        assert controller.get_snapshot()["available_load_count"] == 0

        # Once the pause is over it is tried again; hot water was drawn meanwhile.
        full_tank.accepts_power = True
        await run_plant(
            hass,
            clock,
            controller,
            plant,
            start=datetime(2027, 4, 10, 12, 29, 0, tzinfo=LJ),
            end=datetime(2027, 4, 10, 12, 46, 0, tzinfo=LJ),
            profile=_steady(0.0, 2400.0),
        )
        assert [call.split()[1] for call in plant.calls][2:] == ["turn_on"]
        assert load.idle_backoff_seconds == 0.0
        assert load.idle_backoff_until is None


# ------------------------------------------------------------- statistics


def test_active_load_sensors_record_long_term_statistics() -> None:
    by_key = {description.key: description for description in STATUS_SENSORS}
    for key in (
        "active_load_cumulative_mopped_up_wh",
        "active_load_cumulative_overshoot_wh",
        "active_load_cumulative_undershoot_wh",
    ):
        assert by_key[key].state_class is SensorStateClass.TOTAL_INCREASING
        assert by_key[key].device_class is SensorDeviceClass.ENERGY
    for key in ("active_load_target_wh", "active_load_measured_wh"):
        assert by_key[key].state_class is SensorStateClass.MEASUREMENT
