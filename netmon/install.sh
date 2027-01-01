#!/usr/bin/env bash
# Install or upgrade netmon on Ubuntu Server 24.04 LTS or newer: a small Proxmox VM with the UPS's
# USB cable passed through to it. It can share the gatekeeper's VM: it then sits beside the
# gatekeeper, with its own user and page, and reads devices through it on 127.0.0.1.
#
#   sudo ./netmon/install.sh --ha-ip 10.10.10.20 [--proxmox-ip 10.10.10.10] [--admin-ip 10.10.10.41]
#        [--web-ip 10.10.10.31] [--web-port 443] [--allow 10.10.10.0/24] [--ups-name vertiv] [--no-ups]
#        [--no-ssh-hardening]
#
# It changes this machine only:
#  - Network UPS Tools (NUT) for the UPS on USB. Home Assistant (--ha-ip) reads it over the network
#    with a read-only login; the Proxmox host (--proxmox-ip) watches it too, so it shuts down
#    cleanly before the battery runs out. This VM shuts itself down then as well.
#  - the dashboard service (read only), with Caddy in front: HTTPS and a login.
#  - the firewall: NUT only from Home Assistant and the Proxmox host, the dashboard only from --allow
#    (default: --admin-ip), SSH only from --admin-ip. Automatic security updates; key-only SSH.
# Your network devices, the gatekeeper and Home Assistant are not touched.
set -euo pipefail
umask 027

APP=/opt/netmon
CONF=/etc/netmon
SVC_USER=netmon
HA_IP=""
PROXMOX_IPS=()
ADMIN_IP=""
WEB_IP=""
WEB_PORT=443
ALLOW=()
UPS_NAME=vertiv
WITH_UPS=1
HARDEN_SSH=1
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

say() { printf '\n== %s\n' "$*"; }
die() { printf 'Stopped: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --ha-ip) HA_IP="${2:-}"; shift 2 ;;
    --proxmox-ip) PROXMOX_IPS+=("${2:-}"); shift 2 ;;
    --admin-ip) ADMIN_IP="${2:-}"; shift 2 ;;
    --web-ip) WEB_IP="${2:-}"; shift 2 ;;
    --web-port) WEB_PORT="${2:-}"; shift 2 ;;
    --allow) ALLOW+=("${2:-}"); shift 2 ;;
    --ups-name) UPS_NAME="${2:-}"; shift 2 ;;
    --no-ups) WITH_UPS=0; shift ;;
    --no-ssh-hardening) HARDEN_SSH=0; shift ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "run it with sudo"
. /etc/os-release
[ "${ID:-}" = "ubuntu" ] || die "this script is for Ubuntu Server (found ${PRETTY_NAME:-unknown})"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "this needs Ubuntu 24.04 LTS or newer"
[ -d "$SRC/netmon/netmon" ] && [ -f "$SRC/custom_components/aerohive_local/parsers.py" ] || die "run it from the repository (netmon/install.sh)"
# On the gatekeeper's own VM, netmon goes beside it: its own service user, its own Caddy site,
# and it reads devices through the gatekeeper on 127.0.0.1 (the gatekeeper's readers).
ON_GATEKEEPER=0
if [ -d /etc/aerohive-gatekeeper ] || { [ -f /etc/caddy/Caddyfile ] && grep -q 'aerohive-gatekeeper' /etc/caddy/Caddyfile; }; then
  ON_GATEKEEPER=1
  echo "The gatekeeper is on this machine: netmon goes beside it and leaves its settings, logins and page alone."
fi

valid_ip() { python3 -c 'import ipaddress,sys; ipaddress.ip_address(sys.argv[1])' "$1" 2>/dev/null; }
valid_net() { python3 -c 'import ipaddress,sys; ipaddress.ip_network(sys.argv[1], strict=False)' "$1" 2>/dev/null; }
[ -n "$HA_IP" ] || die "give Home Assistant's address: --ha-ip 10.10.10.20 (it reads the UPS)"
valid_ip "$HA_IP" || die "--ha-ip $HA_IP is not an IP address"
for ip in "${PROXMOX_IPS[@]}"; do valid_ip "$ip" || die "--proxmox-ip $ip is not an IP address"; done
if [ -z "$ADMIN_IP" ] && [ -n "${SSH_CLIENT:-}" ]; then
  ADMIN_IP="${SSH_CLIENT%% *}"
  echo "SSH will be allowed from $ADMIN_IP (the computer you're connected from); use --admin-ip to change it."
fi
[ -z "$ADMIN_IP" ] || valid_ip "$ADMIN_IP" || die "--admin-ip $ADMIN_IP is not an IP address"
[ -n "$WEB_IP" ] || WEB_IP="$(hostname -I | awk '{print $1}')"
valid_ip "$WEB_IP" || die "--web-ip $WEB_IP is not an IP address of this machine"
[[ "$WEB_PORT" =~ ^[0-9]+$ ]] && [ "$WEB_PORT" -ge 1 ] && [ "$WEB_PORT" -le 65535 ] && [ "$WEB_PORT" != 3493 ] && [ "$WEB_PORT" != 8090 ] \
  || die "--web-port must be 1 to 65535, and not 3493 or 8090"
[ ${#ALLOW[@]} -gt 0 ] || { [ -n "$ADMIN_IP" ] && ALLOW=("$ADMIN_IP"); } || true
for net in "${ALLOW[@]}"; do valid_net "$net" || die "--allow $net is not an address or network such as 10.10.10.0/24"; done
[[ "$UPS_NAME" =~ ^[A-Za-z0-9_-]{1,32}$ ]] || die "--ups-name is letters, digits, - and _"
ADMIN_USER="${SUDO_USER:-}"

say "Packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
PKGS=(python3 python3-venv ufw unattended-upgrades caddy usbutils)
[ "$WITH_UPS" -eq 0 ] || PKGS+=(nut-server nut-client)
apt-get install -y -q "${PKGS[@]}"

install -d -o root -g root -m 0750 "$CONF"
PASSWORDS="$CONF/nut-passwords"

if [ "$WITH_UPS" -eq 1 ]; then
  say "UPS (Network UPS Tools)"
  # Passwords for NUT's logins, made once and kept (root only). Reading the UPS needs no login;
  # these are for the machines that shut down on low battery, and for Home Assistant.
  if [ ! -f "$PASSWORDS" ]; then
    python3 - "$PASSWORDS" <<'PY'
import secrets, sys
with open(sys.argv[1], "w") as f:
    for user in ("upsmon_local", "proxmox", "homeassistant"):
        f.write(f"{user}={secrets.token_urlsafe(18)}\n")
PY
  fi
  chmod 0600 "$PASSWORDS"
  pw() { sed -n "s/^$1=//p" "$PASSWORDS"; }

  VENDOR=""; PRODUCT=""
  if line="$(lsusb | grep -iE ' 10af:|liebert|vertiv|emerson' | head -n1)" && [ -n "$line" ]; then
    VENDOR="$(echo "$line" | sed -E 's/.*ID ([0-9a-fA-F]{4}):([0-9a-fA-F]{4}).*/\1/')"
    PRODUCT="$(echo "$line" | sed -E 's/.*ID ([0-9a-fA-F]{4}):([0-9a-fA-F]{4}).*/\2/')"
    echo "Found the UPS on USB: $line"
  else
    echo "Warning: no Vertiv/Liebert UPS on USB yet. Pass it through from Proxmox (netmon/proxmox-host.sh --pass-usb)"
    echo "and run this script again; NUT is set up for it meanwhile (vendor 10af)."
    VENDOR=10af
  fi
  # Let NUT's driver open the UPS whatever its product id (NUT's own rules list only some).
  cat > /etc/udev/rules.d/62-netmon-ups.rules <<UDEV
# Set by the netmon installer: the UPS on USB belongs to NUT.
SUBSYSTEM=="usb", ATTR{idVendor}=="$VENDOR", MODE="0664", GROUP="nut"
UDEV
  udevadm control --reload-rules && udevadm trigger --subsystem-match=usb || true

  cat > /etc/nut/nut.conf <<'NUT'
# Set by the netmon installer: this machine reads the UPS and answers on the network.
MODE=netserver
NUT
  cat > /etc/nut/ups.conf <<UPS
# Set by the netmon installer. Vertiv Liebert PowerUPS 200 (PSA6) on USB.
maxretry = 3

[$UPS_NAME]
	driver = usbhid-ups
	port = auto
	vendorid = $VENDOR
${PRODUCT:+	productid = $PRODUCT
}	pollinterval = 5
	desc = "Vertiv Liebert PowerUPS 200 PSA6-1500LVT"
UPS
  cat > /etc/nut/upsd.conf <<UPSD
# Set by the netmon installer. The firewall lets only Home Assistant and the Proxmox host reach $WEB_IP:3493.
LISTEN 127.0.0.1 3493
LISTEN $WEB_IP 3493
MAXAGE 25
UPSD
  cat > /etc/nut/upsd.users <<USERS
# Set by the netmon installer. Passwords: $PASSWORDS (root only).
# This machine: shuts itself down on low battery and waits for the others first.
[upsmon_local]
	password = $(pw upsmon_local)
	upsmon primary

# The Proxmox host the UPS powers: shuts down when this machine says so.
[proxmox]
	password = $(pw proxmox)
	upsmon secondary

# Home Assistant: reads only (no commands, no settings).
[homeassistant]
	password = $(pw homeassistant)
USERS
  cat > /etc/nut/upsmon.conf <<UPSMON
# Set by the netmon installer.
MONITOR $UPS_NAME@localhost 1 upsmon_local $(pw upsmon_local) primary
MINSUPPLIES 1
SHUTDOWNCMD "/sbin/shutdown -h +0"
POWERDOWNFLAG /etc/killpower
POLLFREQ 5
POLLFREQALERT 5
HOSTSYNC 15
DEADTIME 25
FINALDELAY 5
UPSMON
  chown root:nut /etc/nut/*.conf /etc/nut/upsd.users
  chmod 0640 /etc/nut/*.conf /etc/nut/upsd.users
  systemctl restart nut-driver-enumerator.service 2>/dev/null || true
  upsdrvsvcctl resync >/dev/null 2>&1 || true
  systemctl enable --now nut-server nut-monitor >/dev/null 2>&1 || true
  systemctl restart nut-server nut-monitor || true
  sleep 3
  if upsc "$UPS_NAME@localhost" ups.status >/dev/null 2>&1; then
    UPS_MSG="NUT reads the UPS: $(upsc "$UPS_NAME@localhost" ups.status 2>/dev/null), battery $(upsc "$UPS_NAME@localhost" battery.charge 2>/dev/null)%."
  else
    UPS_MSG="NUT can't read the UPS yet: check the USB passthrough, then: sudo systemctl restart nut-driver-enumerator nut-server && upsc $UPS_NAME@localhost"
  fi
  echo "$UPS_MSG"
fi

say "Service user and code"
id -u "$SVC_USER" >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$SVC_USER"
install -d -o root -g root -m 0755 "$APP"
[ -x "$APP/venv/bin/python" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q --upgrade "bcrypt>=4,<6"   # only for: netmon web-user
rm -rf "$APP/app.new" && install -d -m 0755 "$APP/app.new/aerohive_core"
cp -R "$SRC/netmon/netmon" "$APP/app.new/"
cp "$SRC/custom_components/aerohive_local/parsers.py" "$APP/app.new/aerohive_core/"
printf '"""Output parsers shared with the Home Assistant integration."""\n' > "$APP/app.new/aerohive_core/__init__.py"
find "$APP/app.new" -name '__pycache__' -prune -exec rm -rf {} +
chown -R root:root "$APP/app.new" && chmod -R u=rwX,go=rX "$APP/app.new"
rm -rf "$APP/app.old"; [ -d "$APP/app" ] && mv "$APP/app" "$APP/app.old"; mv "$APP/app.new" "$APP/app"; rm -rf "$APP/app.old"
SITE="$("$APP/venv/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
echo "$APP/app" > "$SITE/netmon.pth"
"$APP/venv/bin/python" -I -m compileall -q "$APP/app" >/dev/null
cat > /usr/local/bin/netmon <<WRAP
#!/bin/sh
exec $APP/venv/bin/python -I -m netmon "\$@"
WRAP
chmod 0755 /usr/local/bin/netmon

say "Settings"
if [ ! -f "$CONF/config.toml" ]; then
  GK_URL='http:\/\/10.10.10.30:8443'
  [ "$ON_GATEKEEPER" -eq 0 ] || GK_URL="http:\/\/127.0.0.1:$(sed -n 's/^port *= *\([0-9]*\).*/\1/p' /etc/aerohive-gatekeeper/config.toml 2>/dev/null | head -n1 | grep . || echo 8443)"
  sed "s/name = \"vertiv\"/name = \"$UPS_NAME\"/; s/address = \"10.10.10.31\"/address = \"$WEB_IP\"/; s/^url = \"http:\/\/10.10.10.30:8443\"/url = \"$GK_URL\"/" \
    "$SRC/netmon/config.example.toml" > "$CONF/config.toml"
  echo "Made $CONF/config.toml: put your own machines and links there."
else
  echo "Kept your $CONF/config.toml."
fi
chown root:"$SVC_USER" "$CONF" "$CONF/config.toml"; chmod 0750 "$CONF"; chmod 0640 "$CONF/config.toml"
[ -f "$CONF/secrets.toml" ] || { cp "$SRC/netmon/secrets.example.toml" "$CONF/secrets.toml"; echo "Made $CONF/secrets.toml: put the read-only keys there."; }
chown root:root "$CONF/secrets.toml"; chmod 0600 "$CONF/secrets.toml"
[ ! -f "$PASSWORDS" ] || { chown root:root "$PASSWORDS"; chmod 0600 "$PASSWORDS"; }

say "Service"
install -o root -g root -m 0644 "$SRC/netmon/netmon.service" /etc/systemd/system/netmon.service
systemctl daemon-reload
systemctl enable netmon >/dev/null
if netmon check >/dev/null 2>&1; then systemctl restart netmon; echo "Started."; else
  echo "Not started: the settings have a mistake. See: sudo netmon check"; fi

say "Dashboard page (Caddy, user name and password)"
USERS=/etc/caddy/netmon-users
[ -f "$USERS" ] || install -o root -g caddy -m 0640 /dev/null "$USERS"
# The site itself: netmon web-user puts it in /etc/caddy/netmon.caddy once a login exists.
cat > "$CONF/caddy-site" <<CADDY
# Set by the netmon installer: the dashboard, on $WEB_IP only.
# Logins: sudo netmon web-user NAME   (remove one with --remove)
https://$WEB_IP:$WEB_PORT {
	bind $WEB_IP
	tls internal
	basicauth {
		import $USERS
	}
	header {
		-Server
		Strict-Transport-Security "max-age=31536000"
	}
	reverse_proxy 127.0.0.1:8090
}
CADDY
chmod 0644 "$CONF/caddy-site"
if [ -s "$USERS" ]; then cp "$CONF/caddy-site" /etc/caddy/netmon.caddy; else
  echo "# netmon: no login yet, so no page. sudo netmon web-user NAME" > /etc/caddy/netmon.caddy; fi
chmod 0644 /etc/caddy/netmon.caddy
if [ "$ON_GATEKEEPER" -eq 1 ]; then
  grep -qxF 'import /etc/caddy/netmon.caddy' /etc/caddy/Caddyfile || echo 'import /etc/caddy/netmon.caddy' >> /etc/caddy/Caddyfile
else
  if [ -f /etc/caddy/Caddyfile ] && ! grep -q 'netmon' /etc/caddy/Caddyfile; then cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.before-netmon; fi
  printf '# Set by the netmon installer.\nimport /etc/caddy/netmon.caddy\n' > /etc/caddy/Caddyfile
fi
systemctl enable caddy >/dev/null 2>&1 || true
if [ -s "$USERS" ]; then
  if caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1; then
    systemctl reload-or-restart caddy; WEB_MSG="Kept the existing logins."
  else
    WEB_MSG="Caddy doesn't accept its settings yet: see sudo caddy validate --config /etc/caddy/Caddyfile"
    [ "$ON_GATEKEEPER" -eq 0 ] || WEB_MSG="$WEB_MSG (the gatekeeper's page needs a login too: sudo aerohive-gatekeeper web-user NAME)"
  fi
else
  WEB_MSG="Set a login first:  sudo netmon web-user YOURNAME"
  [ "$ON_GATEKEEPER" -eq 1 ] || systemctl stop caddy 2>/dev/null || true
fi

say "Firewall"
ufw --force default deny incoming >/dev/null
ufw --force default allow outgoing >/dev/null
if [ "$WITH_UPS" -eq 1 ]; then
  ufw allow from "$HA_IP" to "$WEB_IP" port 3493 proto tcp comment 'Home Assistant reads the UPS' >/dev/null
  for ip in "${PROXMOX_IPS[@]}"; do
    ufw allow from "$ip" to "$WEB_IP" port 3493 proto tcp comment 'Proxmox host watches the UPS' >/dev/null
  done
fi
for net in "${ALLOW[@]}"; do
  ufw allow from "$net" to "$WEB_IP" port "$WEB_PORT" proto tcp comment 'dashboard' >/dev/null
done
[ ${#ALLOW[@]} -gt 0 ] || echo "Warning: no --allow or --admin-ip, so the dashboard isn't reachable from anywhere yet."
if [ -n "$ADMIN_IP" ]; then
  ufw allow from "$ADMIN_IP" to any port 22 proto tcp comment 'admin SSH' >/dev/null
else
  ufw limit 22/tcp comment 'SSH (rate limited; give --admin-ip to allow only your computer)' >/dev/null
  echo "Warning: SSH is open to every address (rate limited). Run again with --admin-ip to allow only your computer."
fi
ufw --force enable >/dev/null
ufw status verbose | sed -n '1,24p'

say "Automatic security updates"
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'APT'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT
systemctl enable --now unattended-upgrades >/dev/null 2>&1 || true

say "SSH logins"
has_key=0
for d in /root /home/*; do [ -s "$d/.ssh/authorized_keys" ] && has_key=1; done
if [ -f /etc/ssh/sshd_config.d/10-aerohive-gatekeeper.conf ]; then
  echo "SSH is already set up by the gatekeeper's installer; left as it is."
elif [ "$HARDEN_SSH" -eq 1 ] && [ "$has_key" -eq 1 ]; then
  cat > /etc/ssh/sshd_config.d/10-netmon.conf <<'SSHD'
# Set by the netmon installer: keys only, no root login.
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
X11Forwarding no
AllowAgentForwarding no
AllowTcpForwarding no
MaxAuthTries 3
SSHD
  [ -z "$ADMIN_USER" ] || [ "$ADMIN_USER" = "root" ] || echo "AllowUsers $ADMIN_USER" >> /etc/ssh/sshd_config.d/10-netmon.conf
  if sshd -t; then systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true; echo "SSH now takes keys only."; else
    rm -f /etc/ssh/sshd_config.d/10-netmon.conf; echo "Warning: SSH settings didn't pass sshd's check, so they were left as they were."; fi
else
  echo "SSH passwords are still allowed: no SSH key is set up here yet (or --no-ssh-hardening)."
fi

if [ "$ON_GATEKEEPER" -eq 1 ]; then
  READER_HINT="add  readers = [\"127.0.0.1\"]  under [server] in
    /etc/aerohive-gatekeeper/config.toml, then: sudo aerohive-gatekeeper check && sudo systemctl restart aerohive-gatekeeper"
else
  READER_HINT="on the gatekeeper add  readers = [\"$WEB_IP\"]
    under [server] in /etc/aerohive-gatekeeper/config.toml (or run its installer again with --reader-ip $WEB_IP), then restart it."
fi
NUT_PART=""
if [ "$WITH_UPS" -eq 1 ]; then
  NUT_PART="
 UPS: $UPS_MSG
   Home Assistant: Settings > Devices & services > Add integration > Network UPS Tools
     host $WEB_IP, port 3493, user homeassistant, password: sudo grep homeassistant $PASSWORDS
   Proxmox host (so it shuts down cleanly on low battery), as root there:
     ./netmon/proxmox-host.sh --ups-client $WEB_IP --ups-name $UPS_NAME
     password: sudo grep proxmox $PASSWORDS
"
fi
cat <<DONE

Installed. What's left for you:
$NUT_PART
 1. Put your machines, links and UPSes in $CONF/config.toml, and the read-only OPNsense key and
    Proxmox tokens in $CONF/secrets.toml (or delete those parts). Then:
      sudo netmon check && sudo systemctl restart netmon
 2. To show switch and access point ports, let netmon read through the gatekeeper: $READER_HINT
 3. Dashboard: https://$WEB_IP:$WEB_PORT  (from ${ALLOW[*]:-nowhere yet})
    $WEB_MSG
    Your browser warns about the certificate the first time: Caddy made it on this machine.
DONE
