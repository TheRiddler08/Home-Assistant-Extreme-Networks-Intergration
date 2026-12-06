"""One switch port's network (VLAN), changed after the setup from the port dialog."""

from __future__ import annotations

import pytest

from custom_components.aerohive_local import netplan

from .conftest import HAS_HA


def _plan() -> dict:
    return netplan.normalize(
        {
            "networks": [
                {"id": "home", "name": "Home", "vlan": 50, "subnet": "10.40.33.1/24"},
                {"id": "iot", "name": "IoT", "vlan": 30, "subnet": "10.15.19.1/24"},
            ],
            "devices": {},
        }
    )


def test_compress_ports() -> None:
    assert netplan.compress_ports(["1", "2", "3", "7", "9", "10"]) == "1-3,7,9-10"
    assert netplan.compress_ports(["1/0/1", "1/0/2", "1/0/5"]) == "1/0/1-1/0/2,1/0/5"
    assert netplan.compress_ports([]) == ""


def test_exos_port_to_a_network() -> None:
    cmds = netplan.port_vlan_commands(
        "exos", "5", "home", _plan(), {"Default": 1, "cameras": 30}
    )
    # Home (50) doesn't exist yet: created; IoT already exists as "cameras" (tag 30): the port leaves it.
    assert cmds == [
        "?configure vlan cameras delete ports 5",
        "?configure vlan Default delete ports 5",
        "create vlan home",
        "configure vlan home tag 50",
        "?configure vlan home delete ports 5",
        "configure vlan home add ports 5 untagged",
    ]


def test_exos_port_back_to_default_and_trunk() -> None:
    cmds = netplan.port_vlan_commands(
        "exos", "5", None, _plan(), {"Default": 1, "home": 50, "iot": 30}
    )
    assert cmds[-1] == "configure vlan Default add ports 5 untagged"
    assert {
        "?configure vlan home delete ports 5",
        "?configure vlan iot delete ports 5",
    } <= set(cmds)
    cmds = netplan.port_vlan_commands(
        "exos", "47", "trunk", _plan(), {"Default": 1, "home": 50}
    )
    assert "configure vlan home add ports 47 tagged" in cmds
    assert (
        "configure vlan iot add ports 47 tagged" in cmds and "create vlan iot" in cmds
    )
    assert not any(
        "Default delete" in c for c in cmds
    )  # the trunk keeps VLAN 1 untagged


def test_sr_port_commands() -> None:
    cmds = netplan.port_vlan_commands(
        "switch", "1/0/3", "iot", _plan(), {"default": 1, "Home": 50}
    )
    assert cmds[:4] == ["vlan database", "vlan 30", "vlan name 30 IoT", "exit"]
    assert cmds[4:] == [
        "configure", "interface 1/0/3",
        "vlan participation include 30", "no vlan tagging 30", "vlan pvid 30", "vlan participation exclude 1",
        "no vlan tagging 50", "vlan participation exclude 50",
        "exit", "exit",
    ]  # fmt: skip
    assert not any(
        c.startswith(netplan.OPTIONAL) for c in cmds
    )  # a mode sequence can't skip refusals
    cmds = netplan.port_vlan_commands(
        "switch", "1/0/3", None, _plan(), {"default": 1, "Home": 50, "IoT": 30}
    )
    assert cmds[:4] == [
        "configure",
        "interface 1/0/3",
        "vlan participation include 1",
        "vlan pvid 1",
    ]
    assert (
        "vlan participation exclude 30" in cmds
        and "vlan participation exclude 50" in cmds
    )
    cmds = netplan.port_vlan_commands(
        "switch", "1/0/8", "trunk", _plan(), {"default": 1, "Home": 50, "IoT": 30}
    )
    assert (
        "vlan tagging 30" in cmds
        and "vlan tagging 50" in cmds
        and "vlan pvid 1" in cmds
    )
    assert not any("exclude" in c for c in cmds)


def test_unknown_network() -> None:
    with pytest.raises(ValueError):
        netplan.port_vlan_commands("exos", "5", "nope", _plan(), {})


if HAS_HA:
    from homeassistant.core import HomeAssistant
    from homeassistant.exceptions import HomeAssistantError

    from .test_exos_and_backups import _client, _config_cmds, exos_entry  # noqa: F401
    from .test_init import fake_client  # noqa: F401

    async def test_port_network_after_setup(
        hass: HomeAssistant, exos_entry, hass_ws_client
    ) -> None:  # noqa: F811
        from custom_components.aerohive_local.plan import get_plan

        coordinator = exos_entry.runtime_data
        entry_id = exos_entry.entry_id
        manager = get_plan(hass)
        plan = _plan()
        plan["networks"][0]["switch_ports"] = {entry_id: "3-6"}
        plan["devices"] = {"switch_trunks": {entry_id: "48"}}
        await manager.async_save_plan(plan, {})
        client = _client()
        client.commands.clear()
        port = "5"
        assert port not in coordinator.data.uplink_ports()

        ws = await hass_ws_client(hass)
        await ws.send_json(
            {
                "id": 1,
                "type": "aerohive_local/plan/port_network",
                "entry_id": entry_id,
                "port": port,
                "network": "iot",
            }
        )
        answer = await ws.receive_json()
        assert answer["success"], answer
        assert "configure vlan cameras add ports 5 untagged" in _config_cmds(
            client
        )  # IoT is "cameras" (tag 30) there
        nets = {n["id"]: n for n in manager.plan["networks"]}
        assert (
            nets["home"]["switch_ports"][entry_id] == "3-4,6"
        )  # 6 isn't read from this switch: kept as written
        assert nets["iot"]["switch_ports"][entry_id] == "5"
        device = next(
            d for d in answer["result"]["devices"] if d["entry_id"] == entry_id
        )
        assert (
            device["port_networks"]["5"] == "iot"
            and device["port_networks"]["48"] == "trunk"
        )
        assert manager.audit[-1]["action"] == "port_network"

        # Back to the default network: out of the setup's port lists.
        await manager.async_set_port_network(entry_id, port, None)
        assert "iot" not in {
            n["id"] for n in manager.plan["networks"] if n["switch_ports"].get(entry_id)
        }
        assert "configure vlan Default add ports 5 untagged" in _config_cmds(client)

        # An uplink needs a confirmation; a trunk port can always be made.
        with pytest.raises(HomeAssistantError, match="uplink"):
            await manager.async_set_port_network(entry_id, "48", "home")
        await manager.async_set_port_network(entry_id, "48", "home", force=True)
        assert entry_id not in manager.plan["devices"]["switch_trunks"]
        with pytest.raises(HomeAssistantError, match="isn't on"):
            await manager.async_set_port_network(entry_id, "99", "home")
