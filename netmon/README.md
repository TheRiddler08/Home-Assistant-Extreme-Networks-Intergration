# netmon: the UPS and network monitoring dashboard

A small VM next to the gatekeeper that:

- **reads your UPSes** with Network UPS Tools (NUT) and passes their state to Home Assistant over
  the network (Home Assistant's own *Network UPS Tools* integration reads it);
- **shuts the Proxmox host down cleanly** when the battery runs low (the host stops its VMs first);
- **serves one dashboard page**: UPS load, battery and time left, a live network map with link
  speeds and how busy each link is, internet traffic, answer times, switch ports, and your Proxmox
  hosts and VMs, over the last day.

```
                        ┌──────────── Proxmox host (UPS powers it) ────────────┐
Vertiv UPS ──USB──▶     │  netmon VM ── NUT ──▶ Home Assistant (port 3493)     │
                        │      │  └──────────▶ the Proxmox host itself (shutdown)
                        │      ├─ reads ──▶ gatekeeper (read only) ──▶ switches, APs
                        │      ├─ reads ──▶ OPNsense (read-only key)            │
                        │      ├─ reads ──▶ Proxmox hosts (look-only token)     │
                        │      └─ ping ───▶ every machine you list             │
                        └──────────────────────────────────────────────────────┘
WalleCube W150 ──USB──▶ router box (Proxmox, OPNsense VM): NUT there ──▶ netmon and Home Assistant
```

## Its own VM, or the gatekeeper's

Both work; the installer sees which.

| | Its own VM | On the gatekeeper's VM |
| --- | --- | --- |
| Machines to look after | one more | none more |
| Memory and disk | its own (1 CPU, 1 GB, 10 GB) | about 100 MB of memory and 200 MB of disk beside the gatekeeper |
| The gatekeeper's job | unchanged: passwords and nothing else listening | also a web page and NUT on the machine that holds the passwords |
| Reads devices | through the gatekeeper from its address (`readers`) | through the gatekeeper on 127.0.0.1 (`readers = ["127.0.0.1"]`) |
| UPS cable | into the Proxmox host that runs this VM | into the Proxmox host that runs the gatekeeper's VM |

Either way netmon holds **no device passwords**: it runs as its own user, reads switches and access
points *through* the gatekeeper as a read-only address, and the gatekeeper refuses everything else
from it. Its OPNsense key and Proxmox token can only look as well.

On the gatekeeper's VM the installer leaves the gatekeeper's settings, logins and page alone. The
two pages are separate Caddy sites (the gatekeeper's on port 9443, netmon's on 443), each with its
own logins. Caddy starts only once both have a login:

```sh
sudo aerohive-gatekeeper web-user <your name>
sudo netmon web-user <your name>
```

## What's safe to open from where

| Port on netmon | Who may reach it | What it is |
| --- | --- | --- |
| 443 (HTTPS) | `--allow` (default: your computer) | The dashboard, behind a user name and password. Read only. |
| 3493 | Home Assistant and the Proxmox host | NUT. Reading needs no login; nothing can change the UPS without one. |
| 22 | your computer (`--admin-ip`) | SSH, keys only. |

## Install

### 1. The VM (on the Proxmox host the Vertiv UPS powers)

On the gatekeeper's VM, skip making one: plug the UPS into the Proxmox host that runs the
gatekeeper's VM and use that VM's id below. Otherwise make a VM with **Ubuntu Server 24.04 LTS**
(1 CPU, 1 GB of memory, 10 GB of disk), a fixed address (for example 10.10.10.31), and your SSH key.
Check first that the Proxmox storage has room (`lvs`: `data` well under 100%); a full pool pauses
every VM on it. Plug the UPS's **USB-B port on the back** into
that Proxmox host (the USB-A and USB-C ports on the front only charge phones).

On the Proxmox host, as root, from a copy of this repository:

```sh
./netmon/proxmox-host.sh --pass-usb <VM id>     # finds the Vertiv on USB and passes it through
qm reboot <VM id>
```

### 2. netmon on the VM

```sh
sudo apt install -y git
git clone https://github.com/TheRiddler08/Home-Assistant-Extreme-Networks-Intergration.git
cd Home-Assistant-Extreme-Networks-Intergration
sudo ./netmon/install.sh --ha-ip <Home Assistant> --proxmox-ip <that Proxmox host> \
    --admin-ip <your computer> [--allow 10.10.10.0/24]
sudo netmon web-user <your name>
```

It prints whether NUT can read the UPS, and the next steps.

### 3. The Proxmox host shuts down on low battery

On the same Proxmox host, as root:

```sh
./netmon/proxmox-host.sh --ups-client <netmon's address>
```

It asks for the `proxmox` password: on netmon, `sudo grep proxmox /etc/netmon/nut-passwords`.

### 4. The WalleCube W150 on the router box

The W150 is plugged into the router box, which runs Proxmox with OPNsense as a VM. NUT runs on
that box's Proxmox host itself, so it keeps working whatever OPNsense is doing, and the box shuts
down cleanly (OPNsense first) before the W150 runs flat. On the router box, as root:

```sh
./netmon/proxmox-host.sh --ups-server --ups-name w150
```

If OPNsense's *os-nut* plugin or the Home Assistant add-on reads the W150 today, stop that first:
only one program can hold the USB cable. Then point those at the router box instead (NUT
*netclient* in os-nut, or the Network UPS Tools integration in Home Assistant).

### 5. Home Assistant

**Settings → Devices & services → Add integration → Network UPS Tools**, once per UPS:

- Vertiv: netmon's address, port 3493, user `homeassistant`, password from
  `sudo grep homeassistant /etc/netmon/nut-passwords` on netmon.
- W150: the router box's address, user `homeassistant`, password from
  `grep homeassistant /etc/nut/netmon-passwords` on the router box.

The integration's **Power protection (UPS)** card ([docs/ups.md](../docs/ups.md)) can then use either
UPS's sensors.

### 6. The gatekeeper lets netmon read

On the gatekeeper, add netmon under `[server]` in `/etc/aerohive-gatekeeper/config.toml`, then restart:

```toml
readers = ["10.10.10.31"]      # on the gatekeeper's own VM: ["127.0.0.1"]
```

or run the gatekeeper's installer again with `--reader-ip 10.10.10.31` (it also opens its firewall
for netmon). Every non-read from netmon is refused, logged and sent to your alert device.

### 7. Your network in the settings

Edit `/etc/netmon/config.toml`: your machines, the links you want drawn, and which gatekeeper device
each switch or access point is. The example has every option with a comment. Read-only keys go in
`/etc/netmon/secrets.toml`:

- **OPNsense**: a user with only *Status: Interfaces* and *Status: Gateways*, and an API key for it.
- **Proxmox**: Datacenter → Permissions → a user with only the **PVEAuditor** role on `/`, and an
  API token for it (*Privilege Separation* off, or give the token PVEAuditor too).

```sh
sudo netmon check                 # checks the settings and tries each source once
sudo systemctl restart netmon
```

## How much can I plug into the Vertiv?

It's rated **935 W** (1500 VA). Plan for about **750 W**, which leaves room for start-up spikes and
gives longer runtime. The dashboard draws 750 W as a dashed line and turns the bar red above it.
NUT may not report watts for this model; the dashboard then works them out from the UPS's load
percentage × 935 W, and says so. Only the battery-backed outlets count; the surge-only outlets
aren't on the battery.

## Try the page without any of this

```sh
python3 -m netmon demo --port 8090     # from the netmon/ folder; made-up data, talks to nothing
```

## Upgrading

`git pull` and run `install.sh` again: it keeps your settings, keys, NUT passwords and logins.
