"""Home Assistant reaching a device through the gatekeeper: no device password in Home Assistant."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from .conftest import HAS_HA

pytestmark = pytest.mark.skipif(not HAS_HA, reason="Home Assistant not installed")

if HAS_HA:
    from homeassistant import config_entries
    from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
    from homeassistant.core import HomeAssistant
    from homeassistant.data_entry_flow import FlowResultType
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import device_registry as dr

    from custom_components.aerohive_local.const import CONF_DEVICE_TYPE, DOMAIN

    from .gatekeeper_helpers import TOKEN, make_config, start_gatekeeper
    from .test_init import MAC, FakeClient, fake_client  # noqa: F401 - the fixture patches the backups folder

    @pytest.fixture(autouse=True)
    def _allow_localhost_sockets() -> None:
        import pytest_socket

        pytest_socket.enable_socket()
        pytest_socket.socket_allow_hosts(["127.0.0.1"])

    @pytest.fixture
    async def gatekeeper(tmp_path) -> AsyncIterator[tuple[str, str, Any]]:
        cfg = make_config(
            tmp_path,
            {"ap": {"name": "Living room AP", "host": "192.168.1.10", "username": "admin", "allow": ["wifi"]}},
        )
        runner, url, fingerprint, gk = await start_gatekeeper(
            tmp_path, cfg, lambda dev: FakeClient(dev.host, dev.port, dev.username, dev.password)
        )
        yield url, fingerprint, gk
        await runner.cleanup()

    async def test_add_a_device_through_the_gatekeeper(hass: HomeAssistant, gatekeeper) -> None:
        url, fingerprint, gk = gatekeeper
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "gatekeeper"})
        assert result["step_id"] == "gatekeeper"

        bad = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"gatekeeper_url": url, "gatekeeper_token": TOKEN, "gatekeeper_fingerprint": "AB" * 32}
        )
        assert bad["errors"] == {"base": "gatekeeper_certificate"}
        bad = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"gatekeeper_url": url, "gatekeeper_token": "nope", "gatekeeper_fingerprint": fingerprint}
        )
        assert bad["errors"] == {"base": "invalid_auth"}

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"gatekeeper_url": url, "gatekeeper_token": TOKEN, "gatekeeper_fingerprint": fingerprint}
        )
        assert result["step_id"] == "gatekeeper_device"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"gatekeeper_device": "ap"})
        assert result["type"] is FlowResultType.CREATE_ENTRY, result
        entry = result["result"]
        assert entry.unique_id == MAC
        assert entry.data[CONF_DEVICE_TYPE] == "gatekeeper"
        assert CONF_PASSWORD not in entry.data and entry.data[CONF_USERNAME] == "gatekeeper"
        assert "pw-ap-secret" not in str(entry.data)
        await hass.async_block_till_done()
        assert entry.state is config_entries.ConfigEntryState.LOADED

        device_session = gk.devices["ap"].client
        assert "show version" in device_session.commands

        # A kind of change the gatekeeper doesn't allow on this device never reaches it.
        device_session.commands.clear()
        device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, MAC)})
        with pytest.raises(HomeAssistantError, match="gatekeeper refused"):
            await hass.services.async_call(
                DOMAIN, "disconnect_client", {"device_id": device.id, "mac": "E8:B1:FC:5A:1B:2C"}, blocking=True
            )
        assert not any(c.startswith("clear auth") for c in device_session.commands)

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
