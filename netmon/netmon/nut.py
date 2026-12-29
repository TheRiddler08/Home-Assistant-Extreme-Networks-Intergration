"""Network UPS Tools: read a UPS from upsd over its plain-text network protocol (port 3493).

Only reads are used (``LIST UPS``, ``LIST VAR``): no login, no commands, nothing that changes the UPS.
See https://networkupstools.org/docs/developer-guide.chunked/net-protocol.html
"""

from __future__ import annotations

import socket
from dataclasses import dataclass, field
from typing import Any

DEFAULT_PORT = 3493


class NutError(Exception):
    """upsd couldn't be reached or answered with ERR."""


def _unquote(text: str) -> str:
    """'"a \\"b\\""' -> 'a "b"'."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]
    out, escaped = [], False
    for ch in text:
        if escaped:
            out.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        else:
            out.append(ch)
    return "".join(out)


def _split(line: str) -> list[str]:
    """Split a protocol line into words, keeping a quoted value whole."""
    words, cur, quoted, escaped = [], [], False, False
    for ch in line:
        if escaped:
            cur.append(ch)
            escaped = False
        elif ch == "\\" and quoted:
            cur.append(ch)
            escaped = True
        elif ch == '"':
            quoted = not quoted
            cur.append(ch)
        elif ch == " " and not quoted:
            if cur:
                words.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        words.append("".join(cur))
    return [_unquote(w) for w in words]


class NutClient:
    """One short connection per read, so a restarted upsd never leaves us stuck."""

    def __init__(self, host: str = "127.0.0.1", port: int = DEFAULT_PORT, timeout: float = 5.0) -> None:
        self.host, self.port, self.timeout = host, port, timeout

    def _list(self, query: str) -> list[list[str]]:
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                sock.sendall(f"{query}\nLOGOUT\n".encode())
                buf = b""
                while b"\nEND " not in buf and not buf.startswith(b"ERR") and b"\nERR" not in buf:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                    if len(buf) > 1_000_000:
                        raise NutError("upsd sent too much")
        except OSError as err:
            raise NutError(f"can't reach upsd at {self.host}:{self.port}: {err}") from err
        rows: list[list[str]] = []
        started = False
        for raw in buf.decode("utf-8", "replace").splitlines():
            if raw.startswith("ERR"):
                raise NutError(f"upsd: {raw[4:].strip() or 'error'}")
            if raw.startswith("BEGIN LIST"):
                started = True
            elif raw.startswith("END LIST"):
                return rows
            elif started and raw:
                rows.append(_split(raw))
        raise NutError("upsd's answer ended early")

    def list_ups(self) -> dict[str, str]:
        """{name: description}"""
        return {r[1]: (r[2] if len(r) > 2 else "") for r in self._list("LIST UPS") if len(r) >= 2 and r[0] == "UPS"}

    def list_vars(self, ups: str) -> dict[str, str]:
        if not ups or any(c in ups for c in " \n\r\"\\"):
            raise NutError("bad UPS name")
        return {r[2]: (r[3] if len(r) > 3 else "") for r in self._list(f"LIST VAR {ups}") if len(r) >= 3 and r[0] == "VAR"}


STATUS_WORDS = {
    "OL": "on mains", "OB": "on battery", "LB": "low battery", "HB": "high battery", "RB": "replace battery",
    "CHRG": "charging", "DISCHRG": "discharging", "BYPASS": "on bypass", "CAL": "calibrating", "OFF": "output off",
    "OVER": "overloaded", "TRIM": "lowering high mains", "BOOST": "raising low mains", "FSD": "shutting down",
    "ALARM": "alarm",
}  # fmt: skip


def _num(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


@dataclass
class UpsState:
    name: str
    reachable: bool
    error: str | None = None
    model: str | None = None
    status: list[str] = field(default_factory=list)  # ["OL", "CHRG"]
    charge: float | None = None  # %
    runtime: float | None = None  # seconds
    load_percent: float | None = None
    load_watts: float | None = None
    watts_from: str | None = None  # "ups" (ups.realpower) or "load" (load % x rated watts)
    rated_watts: float | None = None
    plan_watts: float | None = None
    input_voltage: float | None = None
    output_voltage: float | None = None
    battery_voltage: float | None = None
    raw: dict[str, str] = field(default_factory=dict)

    @property
    def on_battery(self) -> bool:
        return "OB" in self.status

    @property
    def state(self) -> str:
        """ok | battery | low | problem | unknown: what the dashboard colours by."""
        if not self.reachable or not self.status:
            return "unknown"
        if "LB" in self.status or "FSD" in self.status:
            return "low"
        if "OB" in self.status:
            return "battery"
        if {"OVER", "RB", "OFF"} & set(self.status):
            return "problem"
        return "ok"

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "reachable": self.reachable, "error": self.error, "model": self.model,
            "status": self.status, "status_text": [STATUS_WORDS.get(s, s) for s in self.status], "state": self.state,
            "charge": self.charge, "runtime": self.runtime, "load_percent": self.load_percent, "load_watts": self.load_watts,
            "watts_from": self.watts_from, "rated_watts": self.rated_watts, "plan_watts": self.plan_watts,
            "input_voltage": self.input_voltage, "output_voltage": self.output_voltage, "battery_voltage": self.battery_voltage,
        }  # fmt: skip


def summarize(name: str, values: dict[str, str], rated_watts: float | None = None, plan_watts: float | None = None) -> UpsState:
    """NUT's variables -> what the dashboard shows. Watts come from the UPS if it reports them,
    otherwise from its load percentage and the rated watts in the settings (935 W for a PSA6-1500)."""
    rated = _num(values.get("ups.realpower.nominal")) or rated_watts
    state = UpsState(name=name, reachable=True, raw=dict(values), rated_watts=rated, plan_watts=plan_watts)
    model = " ".join(v for v in (values.get("device.mfr") or values.get("ups.mfr"), values.get("device.model") or values.get("ups.model")) if v)
    state.model = model or None
    state.status = values.get("ups.status", "").split()
    state.charge = _num(values.get("battery.charge"))
    state.runtime = _num(values.get("battery.runtime"))
    state.load_percent = _num(values.get("ups.load"))
    real = _num(values.get("ups.realpower"))
    if real is not None:
        state.load_watts, state.watts_from = real, "ups"
    elif state.load_percent is not None and rated:
        state.load_watts, state.watts_from = round(state.load_percent / 100 * rated, 1), "load"
    state.input_voltage = _num(values.get("input.voltage"))
    state.output_voltage = _num(values.get("output.voltage"))
    state.battery_voltage = _num(values.get("battery.voltage"))
    return state
