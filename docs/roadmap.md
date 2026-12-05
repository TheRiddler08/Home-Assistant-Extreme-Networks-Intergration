# Roadmap and open items

What's planned, what's on hold, and what each open item needs before it can be finished.
Newest decisions first.

## On hold

### Dual WAN (Starlink failover / load balancing)

**On hold** (decided 2026-11-19). The plan: OpenWrt with `mwan3` balances new connections
across the main ISP and Starlink while both are healthy and fails over when one drops.
Nothing for it is in the integration yet. To pick it up again: decide balance vs. failover
only, how health is checked (ping targets, interval), and whether the Setup tab should
generate the `mwan3` configuration (interfaces, members, policies, rules) with the same
rollback as the rest of the network setup.

## Open: Aerohive access points in the network setup

The Setup tab already sends Aerohive APs their Wi-Fi networks, VLAN (user profile),
password, bands, hidden name and max clients. Three things are **not sent yet**. The access
points can do them, but the exact command wording on IQ Engine / HiveOS hasn't been confirmed
on a real device, and a wrong command is rejected and can leave a network half set up. Until
then these are skipped on Aerohive APs, with a note in **Review & apply**:

| Feature | Status on Aerohive | What's needed |
| --- | --- | --- |
| **Per-device keys (local PPSK)** | 0.28.0 sends them with assumed commands (user groups, local users, `security private-psk`); to confirm with the result of an apply. Supported by the APs: keys are stored on the AP, up to 9999 per AP, 1000 per group, each group with its own user profile (VLAN), 1–15 clients per key, instant disconnect with `clear auth roaming-cache mac <mac>` / `clear auth local-cache mac <mac>` ([Extreme's PPSK guide](https://documentation.extremenetworks.com/xiq/legacy/Aerohive_PPSK-Guide.pdf)). The guide only covers HiveManager; CLI wording seen so far is from unofficial notes (`ssid <name> user-group <group>`, `security-object <name> security private-psk …`). | Output of `show running-config` and `show version` from the AP460C (through the `aerohive_local.run_show_command` action; keys are hidden), ideally from an AP that once had a PPSK SSID. Or a read-only check of the CLI's built-in help for `security-object … security` and `user-group`. |
| **WPA3-only** | Expected on IQ Engine 10.x (AP460C runs 10.5). WPA2/WPA3 networks are sent as WPA2 for now. | The protocol-suite name for WPA3-SAE on this firmware (same sources as above). |
| **Client isolation** | Standard Aerohive feature (inter-station traffic). | The exact `ssid <name> …` option name on this firmware. |

When confirmed, each becomes a few lines in `netplan.hiveos_commands` plus tests with the real
output as a fixture (anonymised). Revoking a key should then also disconnect the device on
every AP (`clear auth roaming-cache mac <mac> hive-neighbors`).

## Open: first real apply (2026-11-20)

- **Confirmed 2026-12-07 on AH-7c0680:** `security-object hatest` then `security-object hatest
  security protocol-suite wpa2-aes-psk ascii-key …` works and is stored that way. Without the
  first line the AP dropped the settings silently (0.22.1–0.28.2); 0.28.3 sends it again.
- **AP460C rejected `security-object homeOB`** with `ERROR: Invalid parameter(s)` (the user
  profile before it was accepted). The command form matches HiveManager-written
  configurations and community notes, so the reason is on the AP: an object limit, a name
  rule, or a CLI difference on IQ Engine 10.5. Needed: `show running-config | include
  security-object` and `show running-config | include user-profile` from that AP. Since
  0.18.1 the other networks are applied anyway and the result lists each. 0.22.1 no longer
  sends the bare command (the object is created by its password/VLAN line); waiting for the
  result of the next apply.
- **SR2208P: "port 10 doesn't exist on this switch"** although its saved `show port all`
  lists 1/0/10. Needed: what was typed in the switch's trunk / access port fields, and the
  new error text (0.18.1 shows the ports read from the switch).

## Open: OPNsense in the network setup (0.20.0)

Built from OPNsense's source and tested against a simulated router. To confirm on a real one:
apply one test network and send the review's result, plus a screenshot of Interfaces →
Assignments and Firewall → Rules for the new interface. Everything else on OPNsense
(ports, backups, portal, IPv6, fixed IPs, blocking, forwards) needs the same real-router check.

## Next: more brands

- **UniFi** (0.24.0 reading and controls, 0.25.0 network setup) is built on assumptions: the
  controller's web API as its page uses it. To confirm on a real controller: adding the
  devices, one port off/on, one PoE power-cycle, and one setup apply with a test network and
  Wi-Fi.
- **Netgear:** a Netgear router running OpenWrt is covered (including *Access point only*,
  0.23.0). Netgear's own firmware (Nighthawk, Orbi) has no supported local API for this; Netgear
  business switches (M4250/M4300) have a FASTPATH-style CLI close to the SR switches and could
  be added. Needs: the model and firmware.

## Open: smaller items

- **SR2208P VLANs: confirm the assumed commands.** Built in 0.16.0 with FASTPATH-style
  commands (see [CLI commands](cli-commands.md)). To confirm: the output of `show vlan brief`
  (or `show vlan`) through `aerohive_local.run_show_command`, then one test VLAN applied to a
  spare port and the review's result. If the switch words anything differently, it's a small
  change in `netplan.sr_commands` and `parsers.parse_fastpath_vlans`.
- **Port speed on SR switches and HiveOS ports: confirm the assumed commands** (0.17.0).
  Set one spare port to 100 Mbit/s from its port dialog and send me the result, plus
  `show running-config` afterwards.
- **More than one language** on the onboarding portal.

## Done

- 0.22.0: OPNsense port control, backups (secrets removed), onboarding portal served by Home
  Assistant; IPv6 per network (OpenWrt and OPNsense).
- 0.21.0: fixed IPs with DNS names, block/pause devices, port forwards (OpenWrt and OPNsense).
- 0.20.0: OPNsense as the Setup tab's router (VLANs, interfaces, Kea/Dnsmasq DHCP, firewall
  rules from the access grid), with undo on failure.
- 0.19.0: OPNsense routers read through the REST API.
- 0.17.0: adjustable port speed and duplex (ExtremeXOS documented; SR and HiveOS assumed).
- 0.16.0: key rotation (old and new key together, reminders, confirm or cut-off, scheduled
  every 3/6/12 months, whole network at once); onboarding rules by kind of device (with
  automatic approval), approve/decline actions for phone notifications, requests-per-hour
  limit; SR2208P VLANs (assumed commands).
- 0.15.0: the onboarding portal is fully customisable: texts, logo, colours, device kinds,
  whether devices choose the network, or your own HTML page; live preview.
- 0.14.0: QR codes for keys and Wi-Fi passwords; onboarding portal phase 1 (served by the
  router, requests approved in Home Assistant, the device shown its key and QR code).
- 0.13.0: network setup (networks, access grid, Wi-Fi, per-device keys, review & apply with
  rollback on OpenWrt).
