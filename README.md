# Aerohive, Extreme Networks & OpenWrt (Local SSH) for Home Assistant

[![Validate](https://github.com/TheRiddler08/Home-Assistant-Extreme-Networks-Intergration/actions/workflows/validate.yml/badge.svg)](https://github.com/TheRiddler08/Home-Assistant-Extreme-Networks-Intergration/actions/workflows/validate.yml)
[![Release](https://img.shields.io/github/v/release/TheRiddler08/Home-Assistant-Extreme-Networks-Intergration)](https://github.com/TheRiddler08/Home-Assistant-Extreme-Networks-Intergration/releases)
[![HACS](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Monitor and control **Aerohive / Extreme Networks access points, branch routers, SR switches,
ExtremeXOS switches and OpenWrt routers locally over SSH**, and **OPNsense routers through
their local REST API**. It doesn't use the cloud, HiveManager, ExtremeCloud IQ or an OpenWrt
controller.

![Network panel](docs/images/panel-switch.png)

## Features

- **Network panel and dashboard cards:** a *Network* page in the sidebar with every device,
  a live switch front panel (select a port to turn it or its PoE on and off, restart a PoE
  device, or rename it), Wi-Fi radios and clients, and one-click fixes for configuration
  alerts. Matching dashboard cards. [More →](docs/dashboard.md)
- **Auto-discovery:** scan the network, DHCP discovery, and APs found through a switch's
  LLDP neighbours, or add a device by IP.
- **Network setup:** design the whole network in the panel's *Setup* tab: networks
  (VLANs) with addresses and DHCP, a grid of who can reach what (the firewall), Wi-Fi
  networks, and a key per device (per-device keys, timed keys, revoke). Review the commands
  per device, then apply them to the OpenWrt router, ExtremeXOS switches and access points,
  with automatic rollback on OpenWrt. QR codes to join. [More →](docs/network-setup.md)
- **Onboarding portal:** new devices on the onboarding Wi-Fi ask for access on a page served
  by the router; approve them in Home Assistant and the page shows the device its own
  password and QR code. [More →](docs/onboarding.md)
- **Wi-Fi manager:** list, add, edit and delete SSIDs from the Network panel or a dashboard
  card. Change passwords, choose bands, hide networks, set max clients, on one AP or all of
  them, and turn a network off or on for a while (e.g. guest Wi-Fi for 2 hours).
- **Clients:** wireless and wired clients, per SSID, band and port, with signal and rates.
  Optional device trackers.
- **Radios:** channel, width, TX/EIRP power, noise floor, utilisation.
- **Switches:** port link, speed, throughput and counters; PoE power, status, on/off and
  power cycle; LLDP neighbours; port on/off with uplink protection.
- **System:** firmware, model, serial, uptime, CPU, memory, temperature, fans (RPM), power
  supplies, power usage, VLANs, IP address, reboot.
- **Power-loss protection:** automatic configuration backups, an alert when a device comes
  back from a reboot with a different configuration, boot and unsaved-changes checks
  (ExtremeXOS), Save buttons and a restore action.
- **Network overview:** one *Aerohive Network* device that combines every AP and switch.
- **Safe by design:** one throttled SSH session per device, changes verified against the
  device's reply, passwords never logged or stored in entity states.

## Supported devices

| Device | Status |
| --- | --- |
| Extreme Networks AP460C (IQ Engine 10.5) | ✅ Working |
| Aerohive SR2208P switch (software 1.0.1.28) | ✅ Working |
| Aerohive BR100 (HiveOS) | 🟡 Partial |
| Extreme Networks Summit X450e-48p (ExtremeXOS) | 🧪 Preview, needs testing |
| OpenWrt routers and access points (21.02 and later) | 🧪 Preview, needs testing ([details](docs/openwrt.md)) |
| OPNsense routers (REST API, current releases) | 🧪 Preview, needs testing ([details](docs/opnsense.md)) |
| Ubiquiti UniFi access points and switches (through the UniFi Network controller) | 🧪 Preview, needs testing ([details](docs/unifi.md)) |
| Other HiveOS / IQ Engine APs, SR switches and ExtremeXOS switches | Expected to work, untested |

Full details: [Supported devices](docs/supported-devices.md).

## Installation

**HACS:** HACS → **⋮ → Custom repositories** → add
`https://github.com/TheRiddler08/Home-Assistant-Extreme-Networks-Intergration` as an
**Integration** → install **Aerohive, Extreme Networks & OpenWrt (Local SSH)** → restart Home Assistant.

**Manual:** copy `custom_components/aerohive_local/` into your `config/custom_components/`
folder and restart Home Assistant.

Then go to **Settings → Devices & services → Add integration → Aerohive / Extreme
Networks (Local SSH)**, and choose **Scan my network** or **Enter IP address manually**.
[Installation and setup →](docs/installation.md)

## Documentation

| | |
| --- | --- |
| [Installation and setup](docs/installation.md) | Install, add devices, discovery, options |
| [Supported devices](docs/supported-devices.md) | Tested models, feature matrix, requesting support |
| [Entities](docs/entities.md) | Every sensor, switch and control, with a dashboard example |
| [Network panel and cards](docs/dashboard.md) | The sidebar panel, switch front panel and dashboard cards |
| [Network setup](docs/network-setup.md) | Networks, VLANs, firewall grid, Wi-Fi and per-device keys, applied to every device |
| [Onboarding portal](docs/onboarding.md) | Approving new devices from the onboarding Wi-Fi |
| [Roadmap](docs/roadmap.md) | What's planned, on hold, and what open items need |
| [Wi-Fi manager](docs/wifi.md) | Managing SSIDs and passwords |
| [Network overview](docs/overview.md) | The combined *Aerohive Network* device |
| [OPNsense](docs/opnsense.md) | OPNsense routers through the REST API: monitoring, ports, backups, network setup, fixed IPs, blocking, port forwards, onboarding portal |
| [Power protection (UPS)](docs/ups.md) | Shutting the router and other devices down safely before a UPS (e.g. WalleCube W150, Vertiv PSA6) runs flat |
| [UPS and network dashboard (netmon)](netmon/README.md) | A small VM that reads your UPSes for Home Assistant and shows UPS, network map, traffic and Proxmox on one page |
| [UniFi](docs/unifi.md) | Ubiquiti UniFi access points and switches through their controller |
| [OpenWrt](docs/openwrt.md) | OpenWrt routers and access points: what's read, Wi-Fi control, limits |
| [Switches](docs/switches.md) | SR-series and ExtremeXOS switches: ports, PoE, LLDP |
| [Power-loss protection and backups](docs/backups.md) | Backups, change-after-reboot alerts, restore |
| [Actions](docs/actions.md) | Actions for automations and debugging |
| [How it works](docs/how-it-works.md) | SSH session, safety, glitch protection |
| [CLI commands](docs/cli-commands.md) | Every command used, and which are verified |
| [Development](docs/development.md) | Tests, adding devices, releases |

## Getting help

- **Bug or problem:** [open a bug report](https://github.com/TheRiddler08/Home-Assistant-Extreme-Networks-Intergration/issues/new/choose).
  Attach the diagnostics file (⋮ next to the device under Settings → Devices & services → Download diagnostics; it's redacted).
- **New device or firmware:** [request device support](https://github.com/TheRiddler08/Home-Assistant-Extreme-Networks-Intergration/issues/new/choose).
- **Security issue:** see [SECURITY.md](SECURITY.md).

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE). Not affiliated with or endorsed by Extreme Networks. Aerohive, HiveOS and
IQ Engine are trademarks of their respective owners.
