"""WiNG 7 access points (Extreme AP410i/e): read only. Synthetic output until real captures exist."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from custom_components.aerohive_local import commands, parsers

from .conftest import HAS_HA, load_fixture

WING_MAC = "00:04:96:1a:2b:3c"


def _responses() -> dict[str, str]:
    return {
        "show version": load_fixture("synthetic_wing_show_version.txt"),
        "show wireless client": load_fixture("synthetic_wing_show_wireless_client.txt"),
        "show wireless wlan config": load_fixture("synthetic_wing_show_wireless_wlan_config.txt"),
        "show running-config": "wlan home\n ssid \"Home Net\"\n wpa-wpa2 psk 0 HomeSecret123\n!\nuser admin password 1 abcdef role superuser\n",
    }


def test_version_and_detection() -> None:
    text = load_fixture("synthetic_wing_show_version.txt")
    assert parsers.dialect_from_version(text) == "wing"
    assert parsers.dialect_from_version(load_fixture("ap460c_show_version.txt")) == "hiveos"
    info = parsers.parse_wing_version(text)
    assert (info.platform, info.firmware, info.mac, info.serial) == ("AP410i", "7.3.1.0-012R", WING_MAC, "1925Y-10456")
    assert info.uptime_seconds == 3 * 86400 + 4 * 3600 + 5 * 60 and info.os_name == "WiNG"


def test_clients_and_wlans() -> None:
    clients = parsers.parse_wing_clients(load_fixture("synthetic_wing_show_wireless_client.txt"))
    pi = clients["b8:27:eb:cc:dd:02"]
    assert (pi.ip, pi.ssid, pi.vlan, pi.extra["vendor"], pi.extra["radio"]) == ("10.15.19.40", "iot", "30", "Raspberry Pi", "R1")
    assert len(clients) == 2
    wlans = parsers.parse_wing_wlans(load_fixture("synthetic_wing_show_wireless_wlan_config.txt"))
    assert [(w.name, w.ssid, w.enabled, w.vlan) for w in wlans] == [
        ("home", "Home Net", True, "50"), ("iot", "IoT", True, "30"), ("guest", "Guest", False, "40"),
    ]  # fmt: skip
    assert parsers.parse_wing_wlans("") == [] and parsers.parse_wing_clients("% Invalid input") == {}


def test_secrets_in_wing_config_are_hidden() -> None:
    text = commands.redact(_responses()["show running-config"])
    assert "HomeSecret123" not in text and "abcdef" not in text and "wpa-wpa2 psk 0 ***" in text


if HAS_HA:
    from homeassistant.core import HomeAssistant
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.aerohive_local.const import DOMAIN

    from .test_init import USER_INPUT, FakeClient, fake_client  # noqa: F401

    @pytest.fixture
    async def wing_entry(hass: HomeAssistant):
        original_init = FakeClient.__init__

        def init(self, *args: Any, **kwargs: Any) -> None:
            original_init(self, *args, **kwargs)
            self.hostname = "ap410-1A2B3C"
            self.responses = _responses()

        with patch.object(FakeClient, "__init__", init):
            entry = MockConfigEntry(domain=DOMAIN, unique_id=WING_MAC, title="ap410-1A2B3C", minor_version=3, data=USER_INPUT)
            entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            yield entry

    def _id(hass: HomeAssistant, platform: str, key: str) -> str | None:
        return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{WING_MAC}_{key}")

    async def test_wing_ap_is_watched_read_only(hass: HomeAssistant, wing_entry) -> None:
        client = FakeClient.instances[-1]
        assert client.dialect == "wing"
        coordinator = wing_entry.runtime_data
        assert coordinator.data.version.platform == "AP410i"
        clients = hass.states.get(_id(hass, "sensor", "clients"))
        assert clients.state == "2"
        assert {c["ssid"] for c in clients.attributes["clients"]} == {"Home Net", "IoT"}
        wlans = hass.states.get(_id(hass, "sensor", "wlans_enabled"))
        assert wlans.state == "2" and wlans.attributes["disabled"] == ["Guest"]
        assert _id(hass, "button", "reboot") is None and _id(hass, "button", "save_config") is None
        assert not [e for e in er.async_entries_for_config_entry(er.async_get(hass), wing_entry.entry_id) if e.domain in ("switch", "number", "text")]

        # Nothing that changes it gets through, whichever way it's asked.
        sent = list(client.commands)
        for name, args in (("async_reboot", ()), ("async_save_config", ()), ("async_disconnect_client", ("f0:18:98:aa:bb:01",))):
            with pytest.raises(HomeAssistantError, match="read only"):
                await getattr(coordinator, name)(*args)
                pytest.fail(name)
        assert all(c.startswith("show") for c in client.commands[len(sent) :])
        assert not [c for c in client.commands if not c.startswith("show")]
