"""UPS power protection: reading the UPS's sensors, deciding, and shutting devices down in order."""

from __future__ import annotations

import pytest

from custom_components.aerohive_local import power as p

from .conftest import HAS_HA

ON = {
    **p.DEFAULTS,
    "enabled": True,
    "charge_entity": "sensor.ups_battery_charge",
    "status_entity": "sensor.ups_status_data",
    "devices": ["r"],
}


def test_readings_and_decisions() -> None:
    # NUT raw status tokens; ALARM is ignored (NUT 2.8.1's false "No battery installed" on WalleCube UPSes).
    assert p.decide(ON, p.reading("ALARM OL", "100", None)) == ("ok", "on mains power")
    assert p.decide(ON, p.reading("OL CHRG", "80", None))[0] == "ok"
    assert p.decide(ON, p.reading("OB DISCHRG", "60", None)) == (
        "on_battery",
        "on battery, 60% left",
    )
    assert p.decide(ON, p.reading("OB", "25", None)) == (
        "shutdown",
        "battery at 25% (shut down at 25%)",
    )
    assert p.decide(ON, p.reading("OB LB", "70", None)) == (
        "shutdown",
        "the UPS reports a low battery",
    )
    # The readable status sensor of Home Assistant's NUT integration.
    assert (
        p.decide(ON, p.reading("On Battery Battery Discharging", "50", None))[0]
        == "on_battery"
    )
    assert p.decide(ON, p.reading("Online", "50", None))[0] == "ok"
    # Runtime in seconds (NUT battery.runtime), only with a runtime sensor chosen.
    with_runtime = {
        **ON,
        "runtime_entity": "sensor.ups_battery_runtime",
        "min_runtime": 5,
    }
    reading = p.reading("OB", "90", "240", "s")
    assert reading.runtime_min == 4.0
    assert p.decide(with_runtime, reading) == (
        "shutdown",
        "4 minutes left (shut down at 5)",
    )
    assert p.decide(ON, reading)[0] == "on_battery"
    assert p.reading("OB", "90", "12", "min").runtime_min == 12.0
    # No status sensor: a charge below 100% counts as on battery.
    no_status = {**ON, "status_entity": None}
    assert p.decide(no_status, p.reading(None, "100", None))[0] == "ok"
    assert p.decide(no_status, p.reading(None, "20", None))[0] == "shutdown"
    assert p.decide(ON, p.reading("unavailable", "unavailable", None))[0] == "ok"
    assert p.decide({**ON, "enabled": False}, p.reading("OB LB", "1", None)) == (
        "ok",
        "off",
    )

    assert p.normalize({"min_charge": 200, "delay": -3, "bogus": 1}) == {
        **p.DEFAULTS,
        "min_charge": 95,
        "delay": 0,
    }
    assert p.validate({**p.DEFAULTS, "enabled": True}) == [
        "Power protection: choose the UPS's battery charge sensor (or its status sensor)", "Power protection: choose what to shut down"
    ]  # fmt: skip


if HAS_HA:
    from unittest.mock import patch

    from homeassistant.core import HomeAssistant
    from homeassistant.exceptions import HomeAssistantError
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_capture_events,
        async_mock_service,
    )

    from custom_components.aerohive_local.plan import get_plan

    from .test_init import FakeClient, entry, fake_client  # noqa: F401
    from .test_openwrt_ha import ow_entry  # noqa: F401
    from .test_opnsense import ENTRY_DATA, router  # noqa: F401

needs_ha = pytest.mark.skipif(
    not HAS_HA, reason="needs pytest-homeassistant-custom-component"
)


@needs_ha
async def test_power_protection(hass: HomeAssistant, entry, ow_entry, router) -> None:
    opn_entry = MockConfigEntry(
        domain="aerohive_local",
        unique_id="02:5a:00:00:01:01",
        title="opnsense",
        minor_version=3,
        data=ENTRY_DATA,
    )
    opn_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(opn_entry.entry_id)
    await hass.async_block_till_done()
    manager = get_plan(hass)
    hass.states.async_set(
        "sensor.ups_battery_charge", "100", {"unit_of_measurement": "%"}
    )
    hass.states.async_set("sensor.ups_status_data", "ALARM OL")
    host_shutdown = async_mock_service(hass, "hassio", "host_shutdown")
    events = async_capture_events(hass, "aerohive_local_ups")
    settings = {
        **ON,
        "devices": [ow_entry.entry_id, opn_entry.entry_id],
        "ha_host": True,
        "delay": 0,
    }

    # A device that can't be shut down is refused.
    with pytest.raises(HomeAssistantError, match="can't be shut down"):
        await manager.async_save_power({**settings, "devices": [entry.entry_id]})
    await manager.async_save_power(settings)
    state = manager.state()["power"]
    assert state["state"] == "ok" and state["reading"]["charge"] == 100.0
    assert (
        state["steps_planned"][-1] == "shut down Home Assistant's own machine"
        and len(state["steps_planned"]) == 3
    )

    hass.states.async_set("sensor.ups_status_data", "OB DISCHRG")
    hass.states.async_set("sensor.ups_battery_charge", "60")
    await hass.async_block_till_done()
    assert (
        manager.power_state["state"] == "on_battery"
        and events[-1].data["action"] == "on_battery"
    )
    assert not host_shutdown

    ow_client = FakeClient.instances[-1] if FakeClient.instances else None
    with patch("custom_components.aerohive_local.opnsense.OPNsenseClient.post") as halt:
        hass.states.async_set("sensor.ups_battery_charge", "24")
        await hass.async_block_till_done()
        await manager._power_task
    assert manager.power_state["state"] == "shut_down"
    assert events[-1].data["action"] == "shutdown" and "24%" in events[-1].data["why"]
    halt.assert_awaited_with("core/system/halt")
    assert any(
        "poweroff" in c for client in FakeClient.instances for c in client.commands
    )
    assert len(host_shutdown) == 1  # Home Assistant's machine last
    assert all(
        step.endswith(("done", "started")) for step in manager.power_state["steps"]
    ), manager.power_state["steps"]

    # It shuts down once; mains power back resets it.
    hass.states.async_set("sensor.ups_battery_charge", "23")
    await hass.async_block_till_done()
    assert len(host_shutdown) == 1
    hass.states.async_set("sensor.ups_status_data", "OL CHRG")
    await hass.async_block_till_done()
    assert (
        manager.power_state["state"] == "ok"
        and events[-1].data["action"] == "power_back"
    )
    del ow_client
