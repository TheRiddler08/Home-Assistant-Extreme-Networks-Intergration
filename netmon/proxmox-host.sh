#!/usr/bin/env bash
# Run as root on a Proxmox VE host, for the UPS that powers it. Three jobs; give the ones you need:
#
#   --pass-usb VMID            Pass the UPS's USB cable through to the netmon VM (Vertiv/Liebert
#                              found by itself; --usb VID:PID for another). The VM needs a restart.
#   --ups-client NETMON_IP     This host watches the UPS that netmon reads and shuts down cleanly
#                              (stopping its VMs first) when netmon says the battery is low.
#                              Asks for the "proxmox" password that netmon's installer made.
#   --ups-server               The UPS is plugged into THIS host (the WalleCube W150 on the router
#                              box): read it here with NUT, answer on --listen so netmon and Home
#                              Assistant can read it, and shut this host down on low battery.
#
#   Options: --ups-name NAME (vertiv; use w150 with --ups-server), --usb VID:PID, --listen IP
#
# It changes only this host: one VM's USB setting, and NUT's settings. Nothing else.
set -euo pipefail
umask 027

PASS_VMID=""; CLIENT_OF=""; SERVER=0; UPS_NAME=""; USB_ID=""; LISTEN_IP=""
say() { printf '\n== %s\n' "$*"; }
die() { printf 'Stopped: %s\n' "$*" >&2; exit 1; }
while [ $# -gt 0 ]; do
  case "$1" in
    --pass-usb) PASS_VMID="${2:-}"; shift 2 ;;
    --ups-client) CLIENT_OF="${2:-}"; shift 2 ;;
    --ups-server) SERVER=1; shift ;;
    --ups-name) UPS_NAME="${2:-}"; shift 2 ;;
    --usb) USB_ID="${2:-}"; shift 2 ;;
    --listen) LISTEN_IP="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done
[ "$(id -u)" -eq 0 ] || die "run it as root on the Proxmox host"
command -v pveversion >/dev/null || die "this isn't a Proxmox VE host"
[ -n "$PASS_VMID$CLIENT_OF" ] || [ "$SERVER" -eq 1 ] || die "give --pass-usb, --ups-client or --ups-server (see --help)"
[ -z "$CLIENT_OF" ] || [ "$SERVER" -eq 0 ] || die "a host is either --ups-client or --ups-server"
valid_ip() { python3 -c 'import ipaddress,sys; ipaddress.ip_address(sys.argv[1])' "$1" 2>/dev/null; }
[ -n "$UPS_NAME" ] || { [ "$SERVER" -eq 1 ] && UPS_NAME=w150 || UPS_NAME=vertiv; }
[[ "$UPS_NAME" =~ ^[A-Za-z0-9_-]{1,32}$ ]] || die "--ups-name is letters, digits, - and _"

find_ups() {  # prints VID:PID of the UPS on USB
  if [ -n "$USB_ID" ]; then
    [[ "$USB_ID" =~ ^[0-9a-fA-F]{4}:[0-9a-fA-F]{4}$ ]] || die "--usb must look like 10af:0004"
    echo "$USB_ID"; return
  fi
  local line
  line="$(lsusb | grep -iE ' (10af|04d8:d005):|liebert|vertiv|emerson|wallecube|smart ups' | head -n1 || true)"
  [ -n "$line" ] || die "no UPS found on USB (lsusb lists none I know). Give it with --usb VID:PID; lsusb shows the ids"
  echo "Found on USB: $line" >&2
  echo "$line" | sed -E 's/.*ID ([0-9a-fA-F]{4}:[0-9a-fA-F]{4}).*/\1/'
}

if [ -n "$PASS_VMID" ]; then
  say "USB passthrough to VM $PASS_VMID"
  [[ "$PASS_VMID" =~ ^[0-9]+$ ]] && qm config "$PASS_VMID" >/dev/null 2>&1 || die "there's no VM $PASS_VMID on this host"
  ID="$(find_ups)"
  VMCONF="$(qm config "$PASS_VMID")"
  if grep -qiE "^usb[0-9]+:.*host=$ID" <<<"$VMCONF"; then
    echo "VM $PASS_VMID already has $ID passed through."
  else
    slot=""
    for n in 0 1 2 3 4; do grep -q "^usb$n:" <<<"$VMCONF" || { slot=$n; break; }; done
    [ -n "$slot" ] || die "VM $PASS_VMID has no free USB slot"
    qm set "$PASS_VMID" "-usb$slot" "host=$ID"
    echo "Done. Restart VM $PASS_VMID (qm reboot $PASS_VMID) so it sees the UPS, then run netmon's installer there."
  fi
fi

if [ -n "$CLIENT_OF" ]; then
  say "Watch the UPS on $CLIENT_OF (NUT, secondary)"
  valid_ip "$CLIENT_OF" || die "--ups-client needs netmon's IP address"
  read -r -s -p "The 'proxmox' password from netmon (sudo grep proxmox /etc/netmon/nut-passwords): " PW; echo
  [ -n "$PW" ] || die "no password given"
  [[ "$PW" =~ ^[A-Za-z0-9_-]+$ ]] || die "that doesn't look like the password netmon made"
  apt-get install -y -q nut-client
  echo "MODE=netclient" > /etc/nut/nut.conf
  cat > /etc/nut/upsmon.conf <<UPSMON
# Set by netmon's proxmox-host.sh: shut this host down (its VMs first) when netmon says the UPS is low.
MONITOR $UPS_NAME@$CLIENT_OF 1 proxmox $PW secondary
MINSUPPLIES 1
SHUTDOWNCMD "/sbin/shutdown -h +0"
POLLFREQ 5
POLLFREQALERT 5
DEADTIME 25
FINALDELAY 5
UPSMON
  chown root:nut /etc/nut/nut.conf /etc/nut/upsmon.conf; chmod 0640 /etc/nut/nut.conf /etc/nut/upsmon.conf
  systemctl enable --now nut-monitor >/dev/null 2>&1 || true
  systemctl restart nut-monitor
  sleep 2
  if upsc "$UPS_NAME@$CLIENT_OF" ups.status >/dev/null 2>&1; then
    echo "This host sees the UPS: $(upsc "$UPS_NAME@$CLIENT_OF" ups.status 2>/dev/null)."
  else
    echo "Can't read $UPS_NAME@$CLIENT_OF yet: check netmon's firewall allows this host (its installer's --proxmox-ip)."
  fi
fi

if [ "$SERVER" -eq 1 ]; then
  say "Read the UPS plugged into this host (NUT, primary)"
  [ -n "$LISTEN_IP" ] || LISTEN_IP="$(hostname -I | awk '{print $1}')"
  valid_ip "$LISTEN_IP" || die "--listen must be this host's IP address"
  ID="$(find_ups)"
  apt-get install -y -q nut-server nut-client
  PASSWORDS=/etc/nut/netmon-passwords
  if [ ! -f "$PASSWORDS" ]; then
    python3 - "$PASSWORDS" <<'PY'
import secrets, sys
with open(sys.argv[1], "w") as f:
    for user in ("upsmon_local", "homeassistant"):
        f.write(f"{user}={secrets.token_urlsafe(18)}\n")
PY
  fi
  chmod 0600 "$PASSWORDS"
  pw() { sed -n "s/^$1=//p" "$PASSWORDS"; }
  echo "MODE=netserver" > /etc/nut/nut.conf
  cat > /etc/nut/ups.conf <<UPS
# Set by netmon's proxmox-host.sh.
maxretry = 3

[$UPS_NAME]
	driver = usbhid-ups
	port = auto
	vendorid = ${ID%%:*}
	productid = ${ID##*:}
	pollinterval = 5
UPS
  cat > /etc/nut/upsd.conf <<UPSD
# Set by netmon's proxmox-host.sh. Reads need no login; nothing here can change the UPS without one.
LISTEN 127.0.0.1 3493
LISTEN $LISTEN_IP 3493
MAXAGE 25
UPSD
  cat > /etc/nut/upsd.users <<USERS
# Set by netmon's proxmox-host.sh. Passwords: $PASSWORDS (root only).
[upsmon_local]
	password = $(pw upsmon_local)
	upsmon primary

# Home Assistant: reads only.
[homeassistant]
	password = $(pw homeassistant)
USERS
  cat > /etc/nut/upsmon.conf <<UPSMON
# Set by netmon's proxmox-host.sh: shut this host down (its VMs, OPNsense too, first) on low battery.
MONITOR $UPS_NAME@localhost 1 upsmon_local $(pw upsmon_local) primary
MINSUPPLIES 1
SHUTDOWNCMD "/sbin/shutdown -h +0"
POWERDOWNFLAG /etc/killpower
POLLFREQ 5
POLLFREQALERT 5
DEADTIME 25
FINALDELAY 5
UPSMON
  chown root:nut /etc/nut/*.conf /etc/nut/upsd.users; chmod 0640 /etc/nut/*.conf /etc/nut/upsd.users
  systemctl restart nut-driver-enumerator.service 2>/dev/null || systemctl restart nut-driver 2>/dev/null || true
  upsdrvsvcctl resync >/dev/null 2>&1 || true
  systemctl enable --now nut-server nut-monitor >/dev/null 2>&1 || true
  systemctl restart nut-server nut-monitor || true
  sleep 3
  if upsc "$UPS_NAME@localhost" ups.status >/dev/null 2>&1; then
    echo "NUT reads the UPS: $(upsc "$UPS_NAME@localhost" ups.status 2>/dev/null), battery $(upsc "$UPS_NAME@localhost" battery.charge 2>/dev/null)%."
  else
    echo "NUT can't read the UPS yet. Unplug and replug its USB cable, then: systemctl restart nut-driver-enumerator nut-server; upsc $UPS_NAME@localhost"
  fi
  cat <<DONE

Done. netmon reads it as:  [[ups]] name = "$UPS_NAME"  host = "$LISTEN_IP"
Home Assistant: Network UPS Tools integration, host $LISTEN_IP, user homeassistant,
  password: grep homeassistant $PASSWORDS
If the Proxmox firewall is on for this host, allow TCP 3493 from netmon and Home Assistant only.
If something else already reads this UPS (OPNsense's os-nut with the USB passed through, or the
Home Assistant add-on), stop that first: only one program can hold the USB cable.
DONE
fi
