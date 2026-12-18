# The gatekeeper

The gatekeeper is a small, locked-down machine that sits between Home Assistant and your network
equipment. It holds every device password, and it checks each command Home Assistant asks it to run
before passing it on. Home Assistant keeps only the gatekeeper's address, a token and the
fingerprint of the gatekeeper's certificate, so a compromised Home Assistant can't log in to your
devices or run anything the gatekeeper doesn't allow.

```
Home Assistant ──HTTPS, token, pinned certificate──▶ gatekeeper ──SSH, checked commands──▶ devices
  (no device passwords)                               (passwords, rules, audit log)
```

## What it checks

Everything is refused unless it's allowed:

- **Reads** (`show ...` commands, one line) always go through. Secrets in the output, such as
  Wi-Fi keys and password lines, are hidden before they reach Home Assistant.
- **Changes** go through only when the device's `allow` list names their kind: `wifi`, `keys`,
  `ports`, `poe`, `vlans`, `dhcp`, `clients` or `restart`. A device with an empty list is read only.
  Saving the configuration is allowed when any change is.
- Each kind matches the exact shapes of the commands the integration builds, not just their first
  word, so extra arguments or a second command on the same line are refused.
- **Never passed on**, whatever the settings: logins and accounts, management addresses, routes,
  SSH, SNMP and time settings, firmware, resets, and restoring whole configurations.
- A block of commands (an Apply) is checked as a whole first: if one command is refused, none of
  it is sent.
- Each device has its own **most changes per hour** (300 by default).
- Every request, allowed or refused, goes in the audit log
  (`/var/log/aerohive-gatekeeper/audit.jsonl`), with passwords hidden.

Try a command without sending it: `sudo aerohive-gatekeeper explain br100 "ssid guest"`.

## What protects the gatekeeper itself

- Only Home Assistant's address may reach the API (the gatekeeper checks it, and so does the
  firewall), and it needs the token. Ten wrong tokens from an address lock it out for 15 minutes.
- HTTPS only, with a certificate Home Assistant pins by its fingerprint.
- The gatekeeper keeps only a hash of the token.
- Device passwords live in `/etc/aerohive-gatekeeper/secrets.toml`, readable by root only, and are
  handed to the service by systemd when it starts. They are never sent to Home Assistant.
- Device SSH keys are checked against the gatekeeper's own list (`aerohive-gatekeeper trust`), so a
  device that changed its key, or something pretending to be it, gets no login.
- The service runs as its own user with no privileges, on a read-only system, with most system
  calls blocked (see `aerohive-gatekeeper.service`).
- The installer turns on the firewall (the API only from Home Assistant, SSH only from your admin
  computer), automatic security updates, and key-only SSH logins once you have an SSH key there.

No setup removes every risk. Keep the gatekeeper updated, give it its own passwords, and let only it
reach your devices' management.

## Install on Ubuntu Server (Proxmox)

1. Make a VM with **Ubuntu Server 24.04 LTS** (1 CPU, 1 GB of memory and 8 GB of disk are plenty),
   give it a fixed address on the network Home Assistant and the devices can reach, and add your
   SSH key during the Ubuntu install.
2. On the VM:
   ```sh
   sudo apt install -y git
   git clone https://github.com/TheRiddler08/Home-Assistant-Extreme-Networks-Intergration.git
   cd Home-Assistant-Extreme-Networks-Intergration
   sudo ./gatekeeper/install.sh --ha-ip <Home Assistant's address> --admin-ip <your computer's address>
   ```
   It prints the token (once) and the fingerprint at the end.
3. Add your devices to `/etc/aerohive-gatekeeper/config.toml` and their logins to
   `/etc/aerohive-gatekeeper/secrets.toml` (examples are in both files).
4. Record each device's SSH key, check the settings and start:
   ```sh
   sudo aerohive-gatekeeper trust --all
   sudo aerohive-gatekeeper check
   sudo systemctl restart aerohive-gatekeeper
   ```
5. In Home Assistant: **Settings → Devices & services → Add integration → Aerohive → Through a
   gatekeeper**, then enter the address, token and fingerprint and pick the device. If a device was
   already added directly, remove it first so its password leaves Home Assistant.
6. Give each device a new password that only the gatekeeper knows, and on your router (for example
   an OPNsense rule) let only the gatekeeper reach the devices' SSH.

To upgrade, `git pull` and run the installer again: it keeps your settings, certificate and token.
A new token: `sudo aerohive-gatekeeper token`, then restart the service and enter it in Home
Assistant when it asks.

## What it doesn't cover yet

- Devices managed over SSH only: Aerohive access points and branch routers (HiveOS), ExtremeXOS
  switches and SR switches. OpenWrt, OPNsense and UniFi still connect from Home Assistant directly.
- Restoring a saved configuration is refused (it would replace everything at once), and saved
  backups have secrets hidden. Restore from the device's own CLI if you need it.
- First-time setup of a switch's management address, routes and time servers is refused; do that
  on the switch itself.
- If the service won't start on an unusual system, `journalctl -u aerohive-gatekeeper` says why.
  The `MemoryDenyWriteExecute=yes` line in the service file is the first to try removing.
