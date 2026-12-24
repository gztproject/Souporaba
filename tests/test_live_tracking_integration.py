"""Live tracking through the real integration: entry setup, manager, storage."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from freezegun import freeze_time
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.energy_sharing.const import (
    CONF_ACTIVE_LOAD_ENABLED,
    CONF_ACTIVE_LOAD_POWER_SENSOR_ENTITY_ID,
    CONF_ACTIVE_LOAD_PRIORITY,
    CONF_ACTIVE_LOAD_SWITCH_ENTITY_ID,
    CONF_ACTIVE_LOADS,
    CONF_FIXED_ALLOCATION_PERCENTAGE,
)

LJ = ZoneInfo("Europe/Ljubljana")
SWITCH = "switch.boiler"
POWER = "sensor.boiler_power"
BOILER_W = 2000.0


async def test_leftover_is_mopped_up_at_the_end_of_the_interval(
    hass: HomeAssistant,
    mock_config_entry_export_and_percentage: MockConfigEntry,
    receiver_import_total_entity: str,
    shared_energy_total_entity: str,
    provider_export_total_entity: str,
) -> None:
    entry = mock_config_entry_export_and_percentage
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_FIXED_ALLOCATION_PERCENTAGE: 100.0,
            CONF_ACTIVE_LOADS: [
                {
                    CONF_ACTIVE_LOAD_SWITCH_ENTITY_ID: SWITCH,
                    CONF_ACTIVE_LOAD_POWER_SENSOR_ENTITY_ID: POWER,
                    CONF_ACTIVE_LOAD_PRIORITY: 0,
                    CONF_ACTIVE_LOAD_ENABLED: True,
                }
            ],
        },
    )
    calls: list[str] = []
    started_at: list[datetime] = []
    boiler_on = False

    def write_boiler(context: object | None = None) -> None:
        hass.states.async_set(SWITCH, "on" if boiler_on else "off", context=context)
        hass.states.async_set(
            POWER,
            str(BOILER_W if boiler_on else 0.0),
            {"unit_of_measurement": "W", "device_class": "power"},
        )

    async def handle_switch(call: ServiceCall) -> None:
        nonlocal boiler_on
        boiler_on = call.service == "turn_on"
        calls.append(call.service)
        if boiler_on:
            started_at.append(dt_util.now())
        write_boiler(call.context)

    hass.services.async_register("switch", "turn_on", handle_switch)
    hass.services.async_register("switch", "turn_off", handle_switch)

    # The provider exports 400 W, all of it shared; the house draws 100 W.
    # 75 Wh are left over per interval: a 2 kW boiler needs 135 s for that.
    import_wh = 100_000.0
    export_wh = 200_000.0

    def write_counters() -> None:
        for entity_id, value in (
            (receiver_import_total_entity, import_wh),
            (shared_energy_total_entity, export_wh),
            (provider_export_total_entity, export_wh),
        ):
            hass.states.async_set(
                entity_id,
                f"{value / 1000.0:.5f}",
                {"unit_of_measurement": "kWh", "device_class": "energy"},
            )

    start = datetime(2027, 5, 15, 11, 50, 0, tzinfo=LJ)
    with freeze_time(start) as clock:
        write_boiler()
        write_counters()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        manager = entry.runtime_data.manager
        controller = manager._active_load_controller  # noqa: SLF001
        assert controller is not None
        # What "Calibrate active loads" would have established.
        controller._loads[0].estimated_power_w = BOILER_W  # noqa: SLF001

        now = start
        owned_while_running: list[str] = []
        while now < datetime(2027, 5, 15, 12, 15, 0, tzinfo=LJ):
            now += timedelta(seconds=5)
            clock.move_to(now)
            import_wh += (100.0 + (BOILER_W if boiler_on else 0.0)) * 5 / 3600.0
            export_wh += 400.0 * 5 / 3600.0
            write_counters()
            controller._integrate_energy()  # noqa: SLF001
            await controller._apply_control()  # noqa: SLF001
            await hass.async_block_till_done()
            if boiler_on:
                owned_while_running = manager.get_active_load_owned_switches()

        snapshot = controller.get_snapshot()
        assert snapshot["live_tracking_active"] is True
        # One run, late in 12:00-12:15, and nothing left running afterwards.
        assert calls == ["turn_on", "turn_off"]
        # 135 s of running plus the 10 s lead before the 12:15 boundary.
        assert started_at == [datetime(2027, 5, 15, 12, 12, 35, tzinfo=LJ)]
        assert owned_while_running == [SWITCH]
        assert manager.get_active_load_owned_switches() == []
        assert manager.data.active_load_owned_switches == []

        # A load running at shutdown is handed back switched off.
        clock.move_to(now + timedelta(minutes=1))
        await controller._async_turn_on_load(  # noqa: SLF001
            controller._loads[0],  # noqa: SLF001
            "test",
        )
        await hass.async_block_till_done()
        assert boiler_on is True
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        assert boiler_on is False
