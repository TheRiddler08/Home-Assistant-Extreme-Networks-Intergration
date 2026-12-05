"""A switch managed over its serial console: a simulated ExtremeXOS console on a pseudo-terminal."""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

from custom_components.aerohive_local.client import AerohiveAuthError, AerohiveClient
from custom_components.aerohive_local.commands import DIALECT_EXOS

from .conftest import load_fixture

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="needs pseudo-terminals"
)
PROMPT = "\r\nX450e-48p.1 # "


class FakeConsole:
    """Answers like an ExtremeXOS console: login, password, then commands (lines end with CR).

    Runs on the event loop (a reader on the pseudo-terminal's master side), no threads.
    """

    def __init__(self, password: str = "s3cret", logged_in: bool = False) -> None:
        import pty
        import tty

        self.master, slave = pty.openpty()
        tty.setraw(slave)
        self.path = os.ttyname(slave)
        self._slave = slave
        self.password = password
        self.state = "prompt" if logged_in else "login"
        self.lines: list[str] = []
        self._buf = b""
        os.set_blocking(self.master, False)
        asyncio.get_running_loop().add_reader(self.master, self._readable)

    def close(self) -> None:
        asyncio.get_running_loop().remove_reader(self.master)
        os.close(self.master)
        os.close(self._slave)

    def send(self, text: str) -> None:
        os.write(self.master, text.encode())

    def _readable(self) -> None:
        try:
            self._buf += os.read(self.master, 1024)
        except OSError:
            return
        while b"\r" in self._buf:
            raw, self._buf = self._buf.split(b"\r", 1)
            line = raw.decode(errors="replace").replace("\x15", "").strip()
            self.lines.append(line)
            if self.state == "login":
                if line:
                    self.state = "password"
                    self.send(f"{line}\r\npassword: ")
                else:
                    self.send("\r\nlogin: ")
            elif self.state == "password":
                if line == self.password:
                    self.state = "prompt"
                    self.send(
                        "\r\n\r\nExtremeXOS\r\nCopyright (C) 1996-2014 Extreme Networks."
                        + PROMPT
                    )
                else:
                    self.state = "login"
                    self.send("\r\nLogin incorrect\r\n\r\nlogin: ")
            elif line == "exit":
                self.state = "login"
                self.send("exit\r\n\r\nlogin: ")
            else:
                self.send(
                    (line + "\r\n" + self.answer(line) + PROMPT) if line else PROMPT
                )

    def answer(self, line: str) -> str:
        if line == "show version":
            return load_fixture("synthetic_exos_show_version.txt").replace("\n", "\r\n")
        if line == "show switch":
            return load_fixture("synthetic_exos_show_switch.txt").replace("\n", "\r\n")
        return ""


@pytest.fixture
async def console():
    fake = FakeConsole()
    yield fake
    fake.close()


async def test_login_and_commands_over_serial(console: FakeConsole) -> None:
    client = AerohiveClient(
        console.path, 0, "admin", "s3cret", serial_port=console.path, baudrate=9600
    )
    out = await client.run("show version")
    assert client.dialect == DIALECT_EXOS and client.hostname == "X450e-48p"
    assert "ExtremeXOS" in out or "X450e" in out
    assert "disable clipaging" in console.lines  # paging off, like over SSH
    switch = await client.run("show switch")
    assert switch.strip()
    await client.close()
    assert console.lines[-1] == "exit"  # the console isn't left logged in


async def test_already_logged_in_console_and_wrong_password() -> None:
    fake = FakeConsole(logged_in=True)
    try:
        client = AerohiveClient(
            fake.path, 0, "admin", "whatever", serial_port=fake.path
        )
        await client.connect()
        assert client.hostname == "X450e-48p"
        await client.close()
    finally:
        fake.close()

    fake = FakeConsole(password="right")
    try:
        client = AerohiveClient(
            fake.path, 0, "admin", "wrong", serial_port=fake.path, connect_timeout=3
        )
        with pytest.raises(AerohiveAuthError, match="refused the username or password"):
            await asyncio.wait_for(client.connect(), 60)
    finally:
        await client._close()
        fake.close()


async def test_missing_port() -> None:
    client = AerohiveClient(
        "/dev/does-not-exist",
        0,
        "admin",
        "x",
        serial_port="/dev/does-not-exist",
        connect_timeout=2,
    )
    with pytest.raises(Exception, match="Cannot open the serial port"):
        await client.connect()


try:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,  # noqa: F401
    )

    HAS_HA = True
except ImportError:
    HAS_HA = False


@pytest.mark.skipif(not HAS_HA, reason="needs pytest-homeassistant-custom-component")
async def test_add_a_switch_on_its_serial_console(hass) -> None:
    from unittest.mock import patch

    from homeassistant.data_entry_flow import FlowResultType

    from custom_components.aerohive_local.const import DOMAIN

    fake = FakeConsole()
    try:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        with patch(
            "custom_components.aerohive_local.config_flow._serial_ports",
            return_value=[(fake.path, "USB serial")],
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"next_step_id": "serial"}
            )
            assert (
                result["step_id"] == "serial"
                and fake.path in result["description_placeholders"]["found"]
            )
            with patch(
                "custom_components.aerohive_local.async_setup_entry", return_value=True
            ):
                result = await hass.config_entries.flow.async_configure(
                    result["flow_id"],
                    {
                        "serial_port": fake.path,
                        "baudrate": "9600",
                        "username": "admin",
                        "password": "s3cret",
                    },
                )
        assert result["type"] is FlowResultType.CREATE_ENTRY, result
        assert result["title"] == "X450e-48p"
        assert (
            result["data"]["serial_port"] == fake.path
            and result["data"]["baudrate"] == 9600
            and result["data"]["scan_interval"] == 120
        )
        assert "exit" in fake.lines  # logged out again after the check
    finally:
        fake.close()
