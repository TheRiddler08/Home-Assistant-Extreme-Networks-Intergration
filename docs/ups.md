# Power protection (UPS)

Shut the router, other devices and Home Assistant's own machine down **safely** before a UPS
runs flat. Home Assistant watches the UPS's battery; when the UPS runs on battery and the
charge (or the runtime left) drops to your limit, it shuts the chosen devices down **in order**.

## 1. Get the UPS into Home Assistant (NUT)

The UPS is read with **Network UPS Tools (NUT)** on the machine its USB cable is plugged into,
and Home Assistant's own **Network UPS Tools** integration. This integration doesn't talk to
the UPS itself.

### Vertiv Liebert PowerUPS 200 (PSA6-1500LVT)

Rated 1500 VA / **935 W**; plan for about 750 W. Its **USB-B port on the back** is the data port
(the front USB-A and USB-C ports only charge; the RJ45 jacks are surge protection only). NUT reads
Liebert PSA UPSes with `usbhid-ups` (USB vendor `10af`). It may not report watts or runtime: the
monitoring dashboard works watts out from the load percentage.

The easiest setup is **netmon** ([netmon/README.md](../netmon/README.md)): a small VM with the UPS's
USB passed through, which runs NUT for Home Assistant, shuts the Proxmox host down cleanly on low
battery, and shows the UPS on a dashboard together with your network.

### WalleCube W150 (and W120)

The W150's USB port is a standard USB power device (`04d8:d005`, "Smart UPS W150"). NUT's
`usbhid-ups` driver reads it (subdriver *openUPS HID*): battery charge, runtime, voltage,
input/output, and the status (`OL` on mains, `OB` on battery, `LB` low battery).

Known NUT 2.8.1 quirks with WalleCube UPSes ([NUT issue #3246](https://github.com/networkupstools/nut/issues/3246)):
a false **"No battery installed!"** alarm (status `ALARM OL`) and a wrong battery temperature.
Charge, runtime and on-battery status are right. Power protection ignores `ALARM` for this
reason. The alarm is fixed in NUT's development version, not yet in a release.

The W150's own app goes through WalleCube's cloud; there's no local network API, so USB + NUT
is the way.

Plug the UPS's USB cable into the machine that should run NUT, then:

| That machine runs | NUT |
| --- | --- |
| **Home Assistant OS** | The *Network UPS Tools* add-on (Settings → Add-ons). Driver `usbhid-ups`, port `auto`. |
| **OPNsense** | The *os-nut* plugin (System → Firmware → Plugins), then Services → Network UPS Tools: driver *usbhid-ups*. Turn on its network server (*listen*) so Home Assistant can read it. OPNsense then also shuts itself down by NUT's own rules. |
| **A Proxmox host** (the router box) | `netmon/proxmox-host.sh --ups-server --ups-name w150` sets up NUT there, readable by Home Assistant and netmon, and shuts the host (OPNsense first) down on low battery. |
| **Linux** | `apt install nut`, `driver = usbhid-ups` and `port = auto` in `ups.conf`, `MODE=netserver` and `LISTEN 0.0.0.0` so Home Assistant can read it. |

Then in Home Assistant: **Settings → Devices & services → Add integration → Network UPS
Tools**, with that machine's address. It makes sensors such as *Battery charge*, *Battery
runtime* and *Status data*.

## 2. Turn on power protection

Network panel → **Setup** → **Power protection (UPS)** → **Settings**:

- **UPS battery charge**: the NUT *Battery charge* sensor.
- **UPS status**: the NUT *Status data* sensor (`OL`, `OB`, `OB LB`…). Without it, a charge
  below 100% counts as "on battery".
- **Runtime left** (optional): the NUT *Battery runtime* sensor.
- **Shut down at**: the charge (default 25%), or the minutes left (default 5) with a runtime sensor.
  A UPS that reports *low battery* (`LB`) also starts the shutdown.
- **Shut down, in this order**: OpenWrt and OPNsense devices (OpenWrt: `poweroff` over SSH;
  OPNsense: `core/system/halt` through the API). **Seconds between devices** (default 30).
- **Then Home Assistant's own machine**: last, on Home Assistant OS or Supervised
  (`hassio.host_shutdown`).

The card shows the UPS's charge, status and what a shutdown would do.

## What happens

1. **On battery**: a notification and the event `aerohive_local_ups` with `action: on_battery`.
2. **At the limit**: a notification, the event with `action: shutdown` and `why`, then each device is
   shut down in order; the card lists each step. It happens once.
3. **Mains power back** (`OL`): a notification and `action: power_back`.

A device that was shut down **stays off until it's powered on again**. A DC UPS like the W150
keeps its output on when mains power returns, so the devices don't restart by themselves.
Turn them on by hand, or let NUT on the UPS machine tell the UPS to cut its output at the end
of the shutdown (NUT's `killpower`/`shutdown.return`, if the UPS supports it) and set the
devices to start when power returns (BIOS: *Power on after AC loss*).

The action `aerohive_local.shutdown` (device, `confirm: true`) shuts one device down, e.g.
from your own automations.
