"""A branch router (BR100) that hands out its own addresses: found in its configuration, turned off by the setup."""

from __future__ import annotations

from custom_components.aerohive_local import netplan as n
from custom_components.aerohive_local.parsers import parse_running_config_summary

CONFIG = """
interface mgt0.1 ip 192.168.85.1 255.255.255.0
interface mgt0.1 vlan 1
interface mgt0.1 dhcp-server ip-pool 192.168.85.2 192.168.85.254
interface mgt0.1 dhcp-server options default-gateway 192.168.85.1
interface mgt0.1 dhcp-server enable
interface mgt0.2 ip 10.99.1.1/24
interface mgt0.3 dhcp-server enable
"""


def test_dhcp_servers_are_read_from_the_configuration() -> None:
    summary = parse_running_config_summary(CONFIG)
    assert summary.dhcp_servers == {"mgt0.1": "192.168.85.1/24", "mgt0.3": None}
    assert (
        parse_running_config_summary(
            "interface mgt0 ip 10.0.0.5 255.255.255.0\n"
        ).dhcp_servers
        == {}
    )


def _plan(**devices) -> dict:
    return n.normalize(
        {
            "networks": [
                {"id": "home", "name": "Home", "vlan": 50, "subnet": "10.40.33.1/24"}
            ],
            "devices": devices,
        }
    )


def test_setup_turns_the_dhcp_server_off() -> None:
    plan = _plan(router="r", dhcp_off=["br", "br", ""])
    assert plan["devices"]["dhcp_off"] == ["br"]
    assert _plan(dhcp_off="nope")["devices"]["dhcp_off"] == []
    args = {
        "radios": {"wifi0": "2.4 GHz"},
        "bound": {},
        "security_objects": {},
        "managed": [],
    }
    out = n.hiveos_commands(
        plan,
        lambda ref: None,
        **args,
        dhcp_off={"mgt0.1": "192.168.85.1/24", "mgt0.3": None},
    )
    group = dict(out.groups)["turn off its DHCP server"]
    assert group == [
        "no interface mgt0.1 dhcp-server enable",
        "no interface mgt0.3 dhcp-server enable",
    ]
    assert out.commands[-2:] == group
    assert any("mgt0.1 (192.168.85.1/24)" in w for w in out.warnings)
    out = n.hiveos_commands(plan, lambda ref: None, **args)
    assert "turn off its DHCP server" not in dict(out.groups)
