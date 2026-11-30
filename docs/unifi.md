# UniFi access points and switches (preview)

Ubiquiti UniFi devices are managed by a **UniFi Network controller**, so Home Assistant talks
to the controller's local API, not to the devices. Supported controllers: UniFi OS consoles
(Cloud Key, UDM, UDR, UCG, UniFi OS Server) and the self-hosted Network application.

> 🧪 **Preview.** Built from the controller's web API as its own web page uses it, and tested
> against responses of that shape; not yet confirmed on a real controller.

## Adding them

1. On the controller, make a **local account** for Home Assistant (UniFi OS: *Admins & Users →
   Create New → Restrict to local access only*). A Ubiquiti cloud account with two-factor
   sign-in can't be used. *View only* is enough to watch; changing ports, PoE and Wi-Fi needs
   *Site Admin* for the Network application.
2. In Home Assistant: **Settings → Devices & services → Add integration → Aerohive, Extreme
   Networks & OpenWrt (Local SSH) → UniFi access points and switches (UniFi controller)**.
3. Enter the controller's address (port **443** for UniFi OS consoles, usually **8443** for the
   self-hosted application), the account, and the **site** (`default` unless you made others).
4. Choose which access points and switches to add. Each becomes its own device. Gateways
   (UDM/UXG as a router) aren't offered yet.

All devices of one controller share one login and one read of the controller per poll.

## What you get

| | Access points | Switches |
| --- | --- | --- |
| Device | model, firmware, uptime, CPU, memory, IP, MAC | the same, plus temperature and PoE budget |
| Ports | the uplink port | every port: link, speed, duplex, traffic, errors, uplink, SFP |
| PoE | | per port: on/off, power, class, delivering; **power-cycle** |
| Wi-Fi | radios (band, channel, width, power, clients), the Wi-Fi networks on each radio | |
| Clients | Wi-Fi clients with signal, rates, connected time, IP and name | wired clients on their port, with VLAN |

## Controls

- **Ports on/off** (switches): sets the port to the controller's *Disabled* setting
  (`forward: disabled` in the device's port overrides); turning it on returns it to its port
  profile. The uplink needs `force`.
- **PoE on/off** (`poe_mode` off/auto) and **power-cycle** (`cmd/devmgr power-cycle`).
- **Wi-Fi networks:** on/off, password and hidden name (`rest/wlanconf`). A UniFi Wi-Fi network
  is on or off for every access point at once, so the per-radio switches don't apply. Adding or
  removing networks and the client limit stay in the controller for now.
- **Disconnect a client** (`cmd/stamgr kick-sta`) and **restart** a device.

## Network setup

UniFi access points and switches take part in the Setup tab. UniFi settings are site-wide, so
the setup is applied **once per controller** (by the first of its devices; the review says which)
and the controller pushes it to every UniFi device:

| What | Controller API | Notes |
| --- | --- | --- |
| Networks | `rest/networkconf`, `purpose: vlan-only`, named `<network> (HA)` | The router (OpenWrt, OPNsense or your own) does addresses, DHCP and firewall. A network that already has that VLAN ID is used as it is and never removed. |
| Wi-Fi networks | `rest/wlanconf` | Password, bands, hidden name, client isolation (`l2_isolation`), WPA2 / WPA2+WPA3 / WPA3. For all access points (the *All APs* group). |
| Per-device keys | `private_preshared_keys` on the Wi-Fi network | Each key with its own network (VLAN). Adding, revoking and rotating keys updates the controller straight away. UniFi doesn't tie a key to a MAC address. |
| Switch ports | a port profile `<network> (HA)` (`rest/portconf`, native network) and the switch's `port_overrides` | Ports listed for devices in a network get that profile; ports that leave the setup go back to their default. Trunk ports need nothing: UniFi ports carry every network by default. |

Only objects Home Assistant made (their IDs are remembered) are changed or removed. A Wi-Fi
network name that already exists in the controller is refused, not taken over. If a step
fails, what that apply created is removed again. Not set on UniFi: the client limit.

## Not (yet) with UniFi

- **Port speed**, **backups** (the controller keeps the configuration and its own backups),
  UniFi gateways, and `run_show_command`.
