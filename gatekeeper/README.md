# The gatekeeper

The gatekeeper is a small, locked-down machine that sits between Home Assistant and your network
equipment. It holds every device password and checks each command Home Assistant asks it to run
before passing it on. Home Assistant keeps only the gatekeeper's address.

```
Home Assistant ──plain HTTP, local network──▶ gatekeeper ──SSH, checked commands──▶ devices
  (no device passwords)                        (passwords, rules, approvals, limits, audit log)
```

## If someone takes over Home Assistant

The gatekeeper is built for that case. Someone in control of Home Assistant:

- **Gets no device passwords.** They live only on the gatekeeper, readable by root.
- **Can only ask for what you allowed.** Each device has its own allow list in
  `/etc/aerohive-gatekeeper/config.toml`; everything else is refused. A device with an empty list
  is read only.
- **Can't open ports or touch the firewall.** Firewall and NAT rules, port forwards, VPNs, routes,
  management addresses, logins, SSH, SNMP, firmware and resets are always refused, whatever the
  settings say. The router (OPNsense) isn't reachable through the gatekeeper at all.
- **Can't slip a command past the check.** Each kind of change matches the exact shape of the
  commands the integration builds, not just a first word. Extra arguments, a second command on the
  same line, or a change typed in the wrong switch mode are refused. Each device's kind of CLI is
  fixed in the settings, so Home Assistant can't claim another.
- **Can't do much at once.** Limits Home Assistant can't change: requests per minute, requests at
  the same time, one request at a time per device, and most changes per minute and per hour for
  each device. A block of changes bigger than the per-minute limit is refused whole.
- **Can't approve its own changes.** Kinds of change you list under `approve` wait until you say
  yes on the gatekeeper over SSH. The service can't write the approval folder, so nothing that
  reaches it can.
- **Can't change the gatekeeper.** There is no API for settings, rules, limits, approvals or the
  diagnostics login. Only root on the gatekeeper changes them, and the firewall lets only your
  computer reach the gatekeeper's SSH.
- **Gets noticed.** Every request, allowed or refused, goes in the audit log
  (`/var/log/aerohive-gatekeeper/audit.jsonl`, passwords hidden). Refused commands, changes,
  restarts, approvals and requests from other addresses can be sent to your alert device, and the
  diagnostics page shows the latest requests.

### No encryption between Home Assistant and the gatekeeper

The link from Home Assistant is plain HTTP on your local network, with no token: you chose that.
The gatekeeper answers only Home Assistant's address (it checks, and so does the firewall). Anything
on your network that can pretend to have that address could send requests too; those still go
through the same allow lists, limits and approvals. From the gatekeeper to each device it's SSH,
which is encrypted, with each device's key checked.

## What it checks

- **Reads** (`show ...` commands) go through. Secrets in the output, such as Wi-Fi keys and password
  lines, are hidden before they reach Home Assistant.
- **Changes** go through only when the device's `allow` list names their kind: `wifi`, `keys`,
  `switch_ports`, `poe`, `vlans`, `dhcp`, `clients` or `restart`. Saving is allowed when any change is.
- A block of commands (an Apply) is checked as a whole first: if one command is refused, none of it
  is sent. On SR switches, the gatekeeper follows the CLI modes (configure, interface, vlan
  database) through the block and checks each command against the mode it would run in.
- Names that contain a refused word (for example an SSID with "nat" or "vpn" in it) must be in
  quotes, or they're refused too.

Try a command without sending it: `sudo aerohive-gatekeeper explain br100 "ssid guest"`.

## Approving a change

Add the kinds to the device's `approve` list (they must also be in `allow`). When Home Assistant
asks for one, it waits (up to 5 minutes by default), you get an alert, and on the gatekeeper:

```sh
sudo aerohive-gatekeeper pending          # what's waiting, with its id
sudo aerohive-gatekeeper approve 3f9a1c   # or: deny 3f9a1c
```

No answer in time means refused.

## Alerts

Set `[alerts] url` in `config.toml` over SSH. The gatekeeper sends each notice to that one address,
as an HTTP POST or a single UDP packet, as plain text or JSON. `config.example.toml` documents the
format and the events, so any device on your network that can text you can receive them.

## Diagnostics page

A read-only page with the devices, limits, waiting approvals, alert delivery and the latest
requests. The service serves it only on the gatekeeper itself; Caddy puts it on the address you gave
the installer (`--web-ip`, port 9443 by default), over HTTPS with Caddy's own certificate (your
browser warns about it the first time), behind a user name and password. The firewall lets only
your computer reach it. Logins are managed over SSH only:

```sh
sudo aerohive-gatekeeper web-user pritner           # add a login or change its password
sudo aerohive-gatekeeper web-user pritner --remove  # remove it
```

## Read-only addresses (the monitoring dashboard)

`readers` under `[server]` lists addresses that may only read: list devices and run `show ...`
commands, at most `reader_requests_per_minute` a minute (120 by default, counted apart from Home
Assistant's). Everything else from them (changes, restarts, closing a session, sequences) is refused,
logged and alerted as *blocked*. [netmon](../netmon/README.md) uses this to show switch ports and
neighbours without holding any device password. An address can't be in both lists.

## OPNsense

Home Assistant and the gatekeeper run nothing on OPNsense. For network changes, Home Assistant's
**Router steps** action (admin only) gives you a list of the changes and a file. You read it, copy
the file to the gatekeeper and run it yourself:

```sh
sudo aerohive-gatekeeper opnsense-apply plan.json --router https://10.10.10.1
```

It shows the changes and asks for `yes`, then for an OPNsense API key and secret, which it uses once
and never saves. It adds no port forwards from the internet and changes no admin, user or SSH
settings. Delete the API key in OPNsense when it's done.

To make sure only you can run commands on OPNsense, see
[docs/opnsense-lockdown.md](../docs/opnsense-lockdown.md). If you use the onboarding portal,
Home Assistant keeps a read-only OPNsense key so it can read the router's ARP table (step 6b
there); it still can't change the router.

## Install on Ubuntu Server (Proxmox)

1. Make a VM with **Ubuntu Server 24.04 LTS** (1 CPU, 1 GB of memory and 8 GB of disk are plenty),
   give it a fixed address on the network Home Assistant and the devices can reach, and add your SSH
   key during the Ubuntu install.
2. On the VM:
   ```sh
   sudo apt install -y git
   git clone https://github.com/TheRiddler08/Home-Assistant-Extreme-Networks-Intergration.git
   cd Home-Assistant-Extreme-Networks-Intergration
   sudo ./gatekeeper/install.sh --ha-ip <Home Assistant's address> --admin-ip <your computer's address> \
       --web-ip <the address for the diagnostics page>
   ```
3. Add your devices to `/etc/aerohive-gatekeeper/config.toml` (each needs a `dialect`) and their
   logins to `/etc/aerohive-gatekeeper/secrets.toml`. Examples are in both files.
4. Record each device's SSH key, add a diagnostics login, check the settings and start:
   ```sh
   sudo aerohive-gatekeeper trust --all
   sudo aerohive-gatekeeper web-user <name>
   sudo aerohive-gatekeeper check
   sudo systemctl restart aerohive-gatekeeper
   ```
5. In Home Assistant: **Settings → Devices & services → Add integration → Aerohive → Through a
   gatekeeper**, enter the address (for example `http://10.10.10.30:8443`) and pick the device. If a
   device was already added directly, remove it first so its password leaves Home Assistant. Remove
   any OPNsense entry from Home Assistant too.
6. Give each device a new password that only the gatekeeper knows, and on OPNsense let only the
   gatekeeper reach the devices' SSH.

To upgrade, `git pull` and run the installer again: it keeps your settings, logins and keys.

## A switch on its serial console

A switch you manage only over its console cable (such as the Summit X450e on a USB-serial adapter)
plugs into the gatekeeper instead of into Home Assistant:

1. On a Proxmox VM, pass the adapter through. On the Proxmox host, find it with `lsusb` (an FTDI
   adapter shows as `0403:6001`) and run `qm set <vmid> -usb0 host=0403:6001`, then restart the VM.
2. In the VM, `ls /dev/serial/by-id/` shows its name. Run the installer again (it lets the service
   open USB-serial adapters), then add the switch with `serial_port` instead of `host` (see
   `config.example.toml`) and its console login in `secrets.toml` (`password = ""` if it has none).
3. `sudo aerohive-gatekeeper check`, `sudo systemctl restart aerohive-gatekeeper`, then in Home
   Assistant remove the switch's direct (serial) entry and add it **Through a gatekeeper**.

Only one program can use the console at a time: unplug it from Home Assistant first. There's no SSH
key to record for it (`trust` skips it).

## What protects the gatekeeper itself

- Device passwords live in `/etc/aerohive-gatekeeper/secrets.toml`, readable by root only, and are
  handed to the service by systemd when it starts.
- Device SSH keys are checked against the gatekeeper's own list (`aerohive-gatekeeper trust`), so a
  device that changed its key, or something pretending to be it, gets no login.
- The service runs as its own user with no privileges, on a read-only system, with most system calls
  blocked (see `aerohive-gatekeeper.service`).
- The installer turns on the firewall (the API only from Home Assistant, SSH and the diagnostics page
  only from your computer), automatic security updates, key-only SSH logins once you have an SSH key
  there, and SSH logins for your own user only.

## What it doesn't cover

- A taken-over Home Assistant can still make the changes you allowed without approval, within the
  limits. Put anything that matters under `approve`.
- Whoever gets root on the gatekeeper has the device passwords. Keep it updated and reachable only
  from your computer.
- Devices managed over SSH or a serial console only: Aerohive access points and branch routers
  (HiveOS), ExtremeXOS switches and SR switches. OpenWrt and UniFi still connect from Home Assistant directly.
- Restoring a saved configuration is refused (it would replace everything at once). First-time
  setup of a switch's management address, routes and time servers is refused too; do those on the
  device itself.
- If the service won't start on an unusual system, `journalctl -u aerohive-gatekeeper` says why.
