"""The network setup on UniFi devices, through their UniFi Network controller.

UniFi settings are site-wide, so the setup is applied once per controller (by the first of its
devices in the setup) and the controller pushes it to every access point and switch:

1. **Networks** become VLAN-only networks (``rest/networkconf``: ``purpose: vlan-only``): the
   router elsewhere does addresses, DHCP and firewall. A network that already has the VLAN ID is
   used as it is.
2. **Wi-Fi networks** (``rest/wlanconf``) on that network, with password, hidden name, bands,
   client isolation and WPA2/WPA3. Per-device keys become UniFi's **private pre-shared keys**
   (each key with its own network/VLAN).
3. **Switch ports** for devices in a network: a port profile per network (``rest/portconf``,
   native network = that network) and the switch's ``port_overrides`` pointing those ports to it.
   Other ports keep their profile; UniFi ports carry every network by default, so trunks need
   nothing.

Only what Home Assistant made is changed: its object IDs are kept in the plan's ``managed``
record, and Wi-Fi networks, networks and profiles you made in the controller are never
changed or removed. A Wi-Fi network name that already exists in the controller (not made here)
is refused rather than taken over. If a step fails, what this apply created is removed again.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from . import netplan

_LOGGER = logging.getLogger(__name__)

MARK = "(HA)"


class SetupError(Exception):
    pass


def controller_key(host: str, site: str) -> str:
    return f"unifi:{host}:{site}"


def _ports(text: str) -> list[int]:
    """'5-8,12' -> [5, 6, 7, 8, 12] (UniFi port numbers)."""
    result: list[int] = []
    for token in str(text or "").replace(" ", "").split(","):
        if not token:
            continue
        if not re.fullmatch(r"\d+(-\d+)?", token):
            raise SetupError(
                f"UniFi switch ports are numbers like 5-8,12 (not {token!r})"
            )
        first, _, last = token.partition("-")
        result += list(range(int(first), int(last or first) + 1))
    return result


def _bands(bands: list[str]) -> tuple[str, list[str]]:
    wanted = [
        b
        for b, label in (("2g", "2.4 GHz"), ("5g", "5 GHz"), ("6e", "6 GHz"))
        if label in bands
    ]
    if set(wanted) >= {"2g", "5g"} and len(wanted) == 2:
        return "both", ["2g", "5g"]
    return (wanted[0] if len(wanted) == 1 else "both"), wanted or ["2g", "5g"]


def wlan_payload(
    wifi: dict[str, Any],
    network_id: str,
    plan: dict[str, Any],
    secret: Callable[[str], str | None],
    net_ids: dict[str, str],
    now: datetime,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """The wlanconf fields for one Wi-Fi network. Returns (payload, secrets, warnings)."""
    band, bands = _bands(wifi.get("bands") or [])
    security = wifi.get("security", "wpa2")
    payload: dict[str, Any] = {
        "name": wifi["ssid"],
        "enabled": bool(wifi.get("enabled", True)),
        "hide_ssid": bool(wifi.get("hidden")),
        "networkconf_id": network_id,
        "wlan_band": band,
        "wlan_bands": bands,
        "l2_isolation": bool(wifi.get("isolate")),
    }
    secrets: list[str] = []
    warnings: list[str] = []
    if security == "open":
        payload["security"] = "open"
    else:
        key = secret(f"wifi:{wifi['id']}")
        if not key:
            raise SetupError(f"{wifi['ssid']}: no password set")
        secrets.append(key)
        payload.update(security="wpapsk", wpa_enc="ccmp", x_passphrase=key)
        payload.update(
            {
                "wpa2": {
                    "wpa_mode": "wpa2",
                    "wpa3_support": False,
                    "wpa3_transition": False,
                },
                "wpa2_wpa3": {
                    "wpa_mode": "wpa2",
                    "wpa3_support": True,
                    "wpa3_transition": True,
                },
                "wpa3": {
                    "wpa_mode": "wpa2",
                    "wpa3_support": True,
                    "wpa3_transition": False,
                },
                "ppsk": {
                    "wpa_mode": "wpa2",
                    "wpa3_support": False,
                    "wpa3_transition": False,
                },
            }.get(security, {"wpa_mode": "wpa2"})  # fmt: skip
        )
    if security == "ppsk":
        keys = []
        for item in netplan.active_keys(plan, now):
            if item.get("wifi") != wifi["id"]:
                continue
            target = net_ids.get(item.get("network") or wifi["network"], network_id)
            for ref in (f"key:{item['id']}", f"key:{item['id']}:next"):
                value = secret(ref)
                if value:
                    keys.append({"password": value, "networkconf_id": target})
                    secrets.append(value)
        payload["private_preshared_keys_enabled"] = True
        payload["private_preshared_keys"] = keys
        if any(
            item.get("mac") for item in plan["keys"] if item.get("wifi") == wifi["id"]
        ):
            warnings.append(
                f"{wifi['ssid']}: UniFi doesn't tie a per-device key to a MAC address; the keys work on any device"
            )
    if wifi.get("max_clients"):
        warnings.append(
            f"{wifi['ssid']}: the client limit isn't set on UniFi (set it in the controller)"
        )
    return payload, secrets, warnings


def describe(
    plan: dict[str, Any],
    switches: dict[str, tuple[str, str]],
    secret: Callable[[str], str | None],
) -> list[str]:
    """What the apply does, for the review. ``switches``: entry id -> (name, MAC)."""
    lines = [
        f"network {net['name']} {MARK}: VLAN {net['vlan']} (VLAN only; the router does addresses)"
        for net in plan["networks"]
    ]
    for wifi in plan["wifi"]:
        security = {
            "open": "open",
            "wpa2": "WPA2",
            "wpa2_wpa3": "WPA2/WPA3",
            "wpa3": "WPA3",
            "ppsk": "WPA2, private pre-shared keys",
        }
        keys = (
            sum(1 for k in plan["keys"] if k.get("wifi") == wifi["id"])
            if wifi.get("security") == "ppsk"
            else 0
        )
        lines.append(
            f"Wi-Fi {wifi['ssid']} on network {wifi['network']}: {security.get(wifi.get('security', 'wpa2'), 'WPA2')}"
            + (f" ({keys} device key(s))" if keys else "")
            + (", hidden" if wifi.get("hidden") else "")
            + (", clients isolated" if wifi.get("isolate") else "")
        )
    for entry_id, (name, _) in switches.items():
        for net in plan["networks"]:
            spec = (net.get("switch_ports") or {}).get(entry_id)
            if spec:
                lines.append(
                    f"{name}: ports {spec} → port profile {net['name']} {MARK} (native network {net['name']})"
                )
    lines.append(
        f"remove networks, Wi-Fi networks and port profiles marked {MARK} that the setup no longer has"
    )
    return lines


async def async_apply(
    controller: Any,
    plan: dict[str, Any],
    secret: Callable[[str], str | None],
    switches: dict[str, str],
    managed: dict[str, list[str]],
    now: datetime,
    *,
    wireless_only: bool = False,
) -> tuple[list[str], list[str], dict[str, list[str]]]:
    """Make the controller match the setup. ``switches``: entry id -> device MAC.

    Returns (done, warnings, managed IDs). Raises SetupError after undoing what it created.
    """
    done: list[str] = []
    warnings: list[str] = []
    created: list[str] = []  # paths to DELETE on failure
    mine = {
        kind: set(managed.get(kind) or [])
        for kind in ("networks", "wlans", "portconfs")
    }

    try:
        # 1. Networks (VLAN only).
        existing = await controller.request("GET", "rest/networkconf") or []
        by_vlan = {
            int(n["vlan"]): n
            for n in existing
            if n.get("vlan_enabled") and str(n.get("vlan") or "").isdigit()
        }
        net_ids: dict[str, str] = {}
        for net in plan["networks"]:
            found = by_vlan.get(int(net["vlan"]))
            if found is not None:
                net_ids[net["id"]] = found["_id"]
                continue
            if wireless_only:
                raise SetupError(
                    f"network {net['name']} isn't on the controller yet: apply the whole setup first"
                )
            answer = await controller.request(
                "POST", "rest/networkconf",
                {"name": f"{net['name']} {MARK}", "purpose": "vlan-only", "vlan_enabled": True, "vlan": int(net["vlan"]), "enabled": True},
            )  # fmt: skip
            new_id = (answer or [{}])[0].get("_id")
            if not new_id:
                raise SetupError(
                    f"network {net['name']}: the controller didn't create it"
                )
            net_ids[net["id"]] = new_id
            mine["networks"].add(new_id)
            created.append(f"rest/networkconf/{new_id}")
            done.append(f"network {net['name']} (VLAN {net['vlan']})")

        # 2. Wi-Fi networks.
        wlans = await controller.request("GET", "rest/wlanconf") or []
        by_name = {w.get("name"): w for w in wlans}
        defaults: dict[str, Any] = {}
        groups = await controller.request("GET", "rest/usergroup") or []
        if groups:
            defaults["usergroup_id"] = next(
                (g["_id"] for g in groups if g.get("attr_hidden_id") == "Default"),
                groups[0]["_id"],
            )
        try:
            ap_groups = await controller.request("GET", "apgroups", v2=True) or []
        except Exception:  # noqa: BLE001 - older controllers have no AP groups
            ap_groups = []
        if ap_groups:
            all_aps = next(
                (
                    g
                    for g in ap_groups
                    if g.get("attr_hidden_id") == "default"
                    or g.get("name") == "All APs"
                ),
                ap_groups[0],
            )
            defaults.update(ap_group_ids=[all_aps["_id"]], ap_group_mode="all")
        wanted_names = set()
        for wifi in plan["wifi"]:
            network_id = net_ids.get(wifi["network"])
            if network_id is None:
                continue
            payload, _, notes = wlan_payload(
                wifi, network_id, plan, secret, net_ids, now
            )
            warnings += notes
            wanted_names.add(wifi["ssid"])
            current = by_name.get(wifi["ssid"])
            if current is not None and current.get("_id") not in mine["wlans"]:
                raise SetupError(
                    f"a Wi-Fi network called {wifi['ssid']} already exists in the UniFi controller; rename or remove it there first"
                )
            if current is not None:
                await controller.request(
                    "PUT", f"rest/wlanconf/{current['_id']}", payload
                )
                done.append(f"Wi-Fi {wifi['ssid']}")
            elif not wireless_only:
                answer = await controller.request(
                    "POST", "rest/wlanconf", {**defaults, **payload}
                )
                new_id = (answer or [{}])[0].get("_id")
                if not new_id:
                    raise SetupError(
                        f"Wi-Fi {wifi['ssid']}: the controller didn't create it"
                    )
                mine["wlans"].add(new_id)
                created.append(f"rest/wlanconf/{new_id}")
                done.append(f"Wi-Fi {wifi['ssid']} (new)")
        if not wireless_only:
            for wlan in wlans:
                if (
                    wlan.get("_id") in mine["wlans"]
                    and wlan.get("name") not in wanted_names
                ):
                    await controller.request("DELETE", f"rest/wlanconf/{wlan['_id']}")
                    mine["wlans"].discard(wlan["_id"])
                    done.append(f"removed Wi-Fi {wlan.get('name')}")

        if wireless_only:
            return done, warnings, {k: sorted(v) for k, v in mine.items()}

        # 3. Switch ports: a port profile per network, ports pointed to it.
        profiles = await controller.request("GET", "rest/portconf") or []
        profile_for: dict[str, str] = {}
        by_profile_name = {p.get("name"): p for p in profiles}
        needed = {
            net["id"]
            for net in plan["networks"]
            if any((net.get("switch_ports") or {}).get(e) for e in switches)
        }
        for net in plan["networks"]:
            if net["id"] not in needed:
                continue
            name = f"{net['name']} {MARK}"
            current = by_profile_name.get(name)
            body = {
                "name": name,
                "forward": "native",
                "native_networkconf_id": net_ids[net["id"]],
            }
            if current is not None and current.get("_id") in mine["portconfs"]:
                await controller.request("PUT", f"rest/portconf/{current['_id']}", body)
                profile_for[net["id"]] = current["_id"]
            else:
                answer = await controller.request("POST", "rest/portconf", body)
                new_id = (answer or [{}])[0].get("_id")
                if not new_id:
                    raise SetupError(
                        f"port profile for {net['name']}: the controller didn't create it"
                    )
                profile_for[net["id"]] = new_id
                mine["portconfs"].add(new_id)
                created.append(f"rest/portconf/{new_id}")
        devices = await controller.request("GET", "stat/device") or []
        by_mac = {str(d.get("mac", "")).lower(): d for d in devices}
        for entry_id, mac in switches.items():
            device = by_mac.get(mac.lower())
            if device is None:
                warnings.append(f"switch {mac} isn't in the controller any more")
                continue
            wanted: dict[int, str] = {}
            for net in plan["networks"]:
                for port in _ports((net.get("switch_ports") or {}).get(entry_id) or ""):
                    if port in wanted:
                        raise SetupError(
                            f"{device.get('name') or mac}: port {port} is in two networks"
                        )
                    wanted[port] = profile_for[net["id"]]
            overrides = [
                dict(o)
                for o in device.get("port_overrides") or []
                if isinstance(o, dict)
            ]
            changed = False
            for item in overrides:  # ports we pointed to our profiles that leave the setup go back to the default
                if (
                    item.get("portconf_id") in mine["portconfs"]
                    and int(item.get("port_idx", -1)) not in wanted
                ):
                    item.pop("portconf_id", None)
                    changed = True
            for port, profile in wanted.items():
                item = next(
                    (o for o in overrides if int(o.get("port_idx", -1)) == port), None
                )
                if item is None:
                    overrides.append({"port_idx": port, "portconf_id": profile})
                    changed = True
                elif item.get("portconf_id") != profile:
                    item["portconf_id"] = profile
                    changed = True
            if changed:
                await controller.request(
                    "PUT", f"rest/device/{device['_id']}", {"port_overrides": overrides}
                )
                done.append(f"{device.get('name') or mac}: {len(wanted)} port(s)")

        # 4. What left the setup: our profiles, then our networks.
        for profile in profiles:
            if (
                profile.get("_id") in mine["portconfs"]
                and profile["_id"] not in profile_for.values()
            ):
                await controller.request("DELETE", f"rest/portconf/{profile['_id']}")
                mine["portconfs"].discard(profile["_id"])
        for net in existing:
            if (
                net.get("_id") in mine["networks"]
                and net["_id"] not in net_ids.values()
            ):
                await controller.request("DELETE", f"rest/networkconf/{net['_id']}")
                mine["networks"].discard(net["_id"])
                done.append(f"removed network {net.get('name')}")
        controller.forget()
    except Exception as err:
        for path in reversed(created):
            try:
                await controller.request("DELETE", path)
            except Exception as undo_err:  # noqa: BLE001
                warnings.append(f"couldn't remove {path}: {undo_err}")
        controller.forget()
        if isinstance(err, SetupError):
            raise
        raise SetupError(str(err)) from err
    return done, warnings, {k: sorted(v) for k, v in mine.items()}
