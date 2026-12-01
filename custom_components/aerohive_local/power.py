"""Power protection: shut devices down safely before a UPS runs flat.

The UPS is read by whatever integration knows it (normally Home Assistant's own **Network UPS
Tools** integration, with NUT running on the machine the UPS's USB cable is plugged into). This
module only looks at three of its sensors: battery charge (%), status, and runtime (optional),
and decides when to act. Pure functions; plan.py does the watching and the shutting down.

Status values understood (NUT): the raw ``ups.status`` tokens (``OL``, ``OB``, ``LB``, ``CHRG``,
``ALARM`` ...) as Home Assistant's NUT integration reports them in its *Status Data* sensor, and
the readable *Status* sensor ("Online", "On Battery", "Battery Low", ...). ``ALARM`` is ignored on
purpose: NUT 2.8.1 reports a false "No battery installed" alarm for WalleCube UPSes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "charge_entity": None,  # sensor.<ups>_battery_charge
    "status_entity": None,  # sensor.<ups>_status_data (raw) or sensor.<ups>_status
    "runtime_entity": None,  # sensor.<ups>_battery_runtime (seconds or minutes)
    "min_charge": 25,  # % left on battery when the shutdown starts
    "min_runtime": 5,  # minutes left on battery when the shutdown starts (with a runtime sensor)
    "devices": [],  # entry ids, shut down in this order
    "ha_host": False,  # then Home Assistant's own machine (Home Assistant OS / Supervised)
    "delay": 30,  # seconds between devices (the last one gets the time to finish)
}


def normalize(settings: dict[str, Any] | None) -> dict[str, Any]:
    result = dict(DEFAULTS)
    for key, value in (settings or {}).items():
        if key in DEFAULTS:
            result[key] = value
    result["devices"] = [str(d) for d in result.get("devices") or []]
    for key, low, high in (
        ("min_charge", 5, 95),
        ("min_runtime", 1, 120),
        ("delay", 0, 600),
    ):
        try:
            result[key] = max(low, min(high, int(result[key])))
        except (TypeError, ValueError):
            result[key] = DEFAULTS[key]
    return result


def validate(settings: dict[str, Any]) -> list[str]:
    errors = []
    if settings.get("enabled"):
        if not settings.get("charge_entity") and not settings.get("status_entity"):
            errors.append(
                "Power protection: choose the UPS's battery charge sensor (or its status sensor)"
            )
        if not settings.get("devices") and not settings.get("ha_host"):
            errors.append("Power protection: choose what to shut down")
    return errors


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


@dataclass
class Reading:
    charge: float | None = None  # %
    runtime_min: float | None = None
    on_battery: bool | None = None  # None: unknown (no status sensor)
    low: bool = False  # the UPS itself says battery low (LB)
    status: str | None = None


def reading(
    status: str | None, charge: Any, runtime: Any, runtime_unit: str | None = None
) -> Reading:
    text = str(status or "").strip()
    tokens = set(text.upper().replace(",", " ").split())
    upper = text.upper()
    on_battery: bool | None = None
    if text and text.lower() not in ("unknown", "unavailable"):
        on_battery = "OB" in tokens or "ON BATTERY" in upper or "DISCHARG" in upper
    runtime_value = _number(runtime)
    if runtime_value is not None:
        unit = (runtime_unit or "s").lower()
        runtime_value = (
            runtime_value
            if unit in ("min", "minutes")
            else runtime_value / 3600 * 60
            if unit in ("s", "sec", "seconds")
            else runtime_value * 60
            if unit in ("h", "hours")
            else runtime_value / 60
        )
    return Reading(
        charge=_number(charge),
        runtime_min=round(runtime_value, 1) if runtime_value is not None else None,
        on_battery=on_battery,
        low="LB" in tokens or "BATTERY LOW" in upper or "LOW BATTERY" in upper,
        status=text or None,
    )


def decide(settings: dict[str, Any], now: Reading) -> tuple[str, str]:
    """('ok' | 'on_battery' | 'shutdown', why)."""
    if not settings.get("enabled"):
        return "ok", "off"
    # Without a status sensor, a falling charge alone counts as "on battery".
    on_battery = (
        now.on_battery
        if now.on_battery is not None
        else (now.charge is not None and now.charge < 100)
    )
    if not on_battery:
        return "ok", "on mains power"
    if now.low:
        return "shutdown", "the UPS reports a low battery"
    if now.charge is not None and now.charge <= settings["min_charge"]:
        return (
            "shutdown",
            f"battery at {now.charge:.0f}% (shut down at {settings['min_charge']}%)",
        )
    if (
        now.runtime_min is not None
        and settings.get("runtime_entity")
        and now.runtime_min <= settings["min_runtime"]
    ):
        return (
            "shutdown",
            f"{now.runtime_min:.0f} minutes left (shut down at {settings['min_runtime']})",
        )
    return (
        "on_battery",
        f"on battery, {now.charge:.0f}% left"
        if now.charge is not None
        else "on battery",
    )
