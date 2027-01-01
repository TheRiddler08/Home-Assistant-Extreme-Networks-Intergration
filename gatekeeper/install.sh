#!/usr/bin/env bash
# Install or upgrade the Aerohive gatekeeper on Ubuntu Server 24.04 LTS or newer, e.g. a Proxmox VM.
#
#   sudo ./install.sh --ha-ip 10.10.10.20 [--admin-ip 10.10.10.41] [--web-ip 10.10.10.30]
#                     [--reader-ip 10.10.10.31] [--port 8443] [--web-port 9443] [--no-ssh-hardening]
#
# Run it from a copy of the repository. It changes this machine only: it installs the service,
# turns on the firewall (the gatekeeper only from Home Assistant; SSH and the diagnostics page only
# from your admin computer), the password-protected diagnostics page (Caddy), automatic security
# updates, and key-only SSH logins for your own account when you already have an SSH key here.
# Your network devices are not touched. --reader-ip lets one more machine (the monitoring
# dashboard, netmon/) read devices through the gatekeeper, and only read.
set -euo pipefail
umask 027

APP=/opt/aerohive-gatekeeper
CONF=/etc/aerohive-gatekeeper
SVC_USER=aerohive-gk
PORT=8443
WEB_PORT=9443
HA_IP=""
ADMIN_IP=""
WEB_IP=""
READER_IP=""
APPROVALS=/var/lib/aerohive-gatekeeper-approvals
HARDEN_SSH=1
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

say() { printf '\n== %s\n' "$*"; }
die() { printf 'Stopped: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --ha-ip) HA_IP="${2:-}"; shift 2 ;;
    --admin-ip) ADMIN_IP="${2:-}"; shift 2 ;;
    --port) PORT="${2:-}"; shift 2 ;;
    --web-ip) WEB_IP="${2:-}"; shift 2 ;;
    --web-port) WEB_PORT="${2:-}"; shift 2 ;;
    --reader-ip) READER_IP="${2:-}"; shift 2 ;;
    --no-ssh-hardening) HARDEN_SSH=0; shift ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "run it with sudo"
. /etc/os-release
[ "${ID:-}" = "ubuntu" ] || die "this script is for Ubuntu Server (found ${PRETTY_NAME:-unknown})"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
  || die "this needs Ubuntu 24.04 LTS or newer (its Python is too old on ${PRETTY_NAME:-this system})"
[ -d "$SRC/gatekeeper/aerohive_gatekeeper" ] && [ -f "$SRC/custom_components/aerohive_local/client.py" ] \
  || die "run it from the repository (gatekeeper/install.sh)"

valid_ip() { python3 -c 'import ipaddress,sys; ipaddress.ip_address(sys.argv[1])' "$1" 2>/dev/null; }
[ -n "$HA_IP" ] || die "give Home Assistant's address: --ha-ip 10.10.10.20"
valid_ip "$HA_IP" || die "--ha-ip $HA_IP is not an IP address"
if [ -z "$ADMIN_IP" ] && [ -n "${SSH_CLIENT:-}" ]; then
  ADMIN_IP="${SSH_CLIENT%% *}"
  echo "SSH will be allowed from $ADMIN_IP (the computer you're connected from); use --admin-ip to change it."
fi
[ -z "$ADMIN_IP" ] || valid_ip "$ADMIN_IP" || die "--admin-ip $ADMIN_IP is not an IP address"
[[ "$PORT" =~ ^[0-9]+$ ]] && [ "$PORT" -ge 1024 ] && [ "$PORT" -le 65535 ] || die "--port must be 1024 to 65535"
[[ "$WEB_PORT" =~ ^[0-9]+$ ]] && [ "$WEB_PORT" -ge 1024 ] && [ "$WEB_PORT" -le 65535 ] && [ "$WEB_PORT" != "$PORT" ] \
  || die "--web-port must be 1024 to 65535 and differ from --port"
[ -n "$WEB_IP" ] || WEB_IP="$(hostname -I | awk '{print $1}')"
valid_ip "$WEB_IP" || die "--web-ip $WEB_IP is not an IP address of this machine"
[ "$WEB_IP" != "$HA_IP" ] || die "--web-ip must be this machine's address, not Home Assistant's"
[ -z "$READER_IP" ] || valid_ip "$READER_IP" || die "--reader-ip $READER_IP is not an IP address"
[ "$READER_IP" != "$HA_IP" ] || die "--reader-ip must be another machine than Home Assistant"
ADMIN_USER="${SUDO_USER:-}"

say "Packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3 python3-venv ufw unattended-upgrades caddy

say "Service user and folders"
id -u "$SVC_USER" >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$SVC_USER"
install -d -o root -g root -m 0755 "$APP" "$APP/app"
install -d -o root -g "$SVC_USER" -m 0750 "$CONF"
install -d -o root -g root -m 0700 "$CONF/keys"
# Approvals: written by root (sudo aerohive-gatekeeper approve), only readable by the service.
install -d -o root -g "$SVC_USER" -m 0750 "$APPROVALS"

say "Python environment"
[ -x "$APP/venv/bin/python" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q --upgrade "aiohttp>=3.9,<4" "asyncssh>=2.21,<3" "bcrypt>=4,<6" "pyserial-asyncio-fast>=0.11"

say "Gatekeeper code (owned by root, read-only for the service)"
rm -rf "$APP/app.new" && install -d -m 0755 "$APP/app.new/aerohive_core"
cp -r "$SRC/gatekeeper/aerohive_gatekeeper" "$APP/app.new/"
for m in client commands parsers guard openwrt opnsense opnsense_setup; do
  cp "$SRC/custom_components/aerohive_local/$m.py" "$APP/app.new/aerohive_core/"
done
printf '"""Device code shared with the Home Assistant integration."""\n' > "$APP/app.new/aerohive_core/__init__.py"
find "$APP/app.new" -name '__pycache__' -prune -exec rm -rf {} +
chown -R root:root "$APP/app.new" && chmod -R u=rwX,go=rX "$APP/app.new"
rm -rf "$APP/app.old"; [ -d "$APP/app" ] && mv "$APP/app" "$APP/app.old"; mv "$APP/app.new" "$APP/app"; rm -rf "$APP/app.old"
SITE="$("$APP/venv/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
echo "$APP/app" > "$SITE/aerohive-gatekeeper.pth"
"$APP/venv/bin/python" -I -m compileall -q "$APP/app" >/dev/null
cat > /usr/local/bin/aerohive-gatekeeper <<WRAP
#!/bin/sh
exec $APP/venv/bin/python -I -m aerohive_gatekeeper "\$@"
WRAP
chmod 0755 /usr/local/bin/aerohive-gatekeeper

say "Settings"
if [ ! -f "$CONF/config.toml" ]; then
  READERS="${READER_IP:+\"$READER_IP\"}"
  sed "s/HA_ADDRESS/$HA_IP/; s/READER_ADDRESSES/$READERS/; s/^port = 8443/port = $PORT/" "$SRC/gatekeeper/config.example.toml" > "$CONF/config.toml"
  echo "Made $CONF/config.toml: add your devices there."
else
  echo "Kept your $CONF/config.toml."
  if [ -n "$READER_IP" ] && ! grep -Eq "^readers *=.*\"$READER_IP\"" "$CONF/config.toml"; then
    echo "To let $READER_IP read, add it to [server] in $CONF/config.toml:  readers = [\"$READER_IP\"]"
  fi
fi
chown root:"$SVC_USER" "$CONF/config.toml"; chmod 0640 "$CONF/config.toml"
if [ ! -f "$CONF/secrets.toml" ]; then
  cp "$SRC/gatekeeper/secrets.example.toml" "$CONF/secrets.toml"
  echo "Made $CONF/secrets.toml: put the device passwords there."
fi
chown root:root "$CONF/secrets.toml"; chmod 0600 "$CONF/secrets.toml"
[ -f "$CONF/known_hosts" ] || : > "$CONF/known_hosts"
chown root:"$SVC_USER" "$CONF/known_hosts"; chmod 0644 "$CONF/known_hosts"

say "USB-serial adapters (switches managed on their console)"
# The service runs in its own user namespace, so it reaches the adapter as its owner, not by group.
cat > /etc/udev/rules.d/60-aerohive-gatekeeper-serial.rules <<UDEV
# Set by the Aerohive gatekeeper installer: USB-serial adapters belong to the gatekeeper service.
SUBSYSTEM=="tty", KERNEL=="ttyUSB[0-9]*|ttyACM[0-9]*", OWNER="$SVC_USER", GROUP="dialout", MODE="0660"
UDEV
udevadm control --reload 2>/dev/null || true
udevadm trigger --subsystem-match=tty 2>/dev/null || true
ls /dev/serial/by-id/ 2>/dev/null | sed 's|^|Serial adapter: /dev/serial/by-id/|' || true

say "Service"
install -o root -g root -m 0644 "$SRC/gatekeeper/aerohive-gatekeeper.service" /etc/systemd/system/aerohive-gatekeeper.service
systemctl daemon-reload
systemctl enable aerohive-gatekeeper >/dev/null
if aerohive-gatekeeper check >/dev/null 2>&1 && [ -s "$CONF/known_hosts" ]; then
  systemctl restart aerohive-gatekeeper
  echo "Started."
else
  echo "Not started yet: add devices, then run the steps printed at the end."
fi

say "Diagnostics page (Caddy, user name and password)"
USERS=/etc/caddy/aerohive-gatekeeper-users
[ -f "$USERS" ] || install -o root -g caddy -m 0640 /dev/null "$USERS"
if [ -f /etc/caddy/Caddyfile ] && ! grep -q 'aerohive-gatekeeper' /etc/caddy/Caddyfile; then
  cp /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.before-gatekeeper"
fi
cat > /etc/caddy/Caddyfile <<CADDY
# Set by the Aerohive gatekeeper installer: the read-only diagnostics page, on $WEB_IP only.
# Logins: sudo aerohive-gatekeeper web-user NAME   (remove one with --remove)
https://$WEB_IP:$WEB_PORT {
	bind $WEB_IP
	tls internal
	basicauth {
		import $USERS
	}
	header {
		-Server
		X-Frame-Options DENY
		Strict-Transport-Security "max-age=31536000"
	}
	reverse_proxy 127.0.0.1:8081
}
CADDY
# The monitoring dashboard (netmon/) may share this machine: keep its page.
[ ! -f /etc/caddy/netmon.caddy ] || echo "import /etc/caddy/netmon.caddy" >> /etc/caddy/Caddyfile
systemctl enable caddy >/dev/null 2>&1 || true
if [ -s "$USERS" ]; then
  systemctl reload caddy 2>/dev/null || systemctl restart caddy
  WEB_MSG="Kept the existing logins."
else
  systemctl stop caddy 2>/dev/null || true
  WEB_MSG="Set a login first:  sudo aerohive-gatekeeper web-user YOURNAME   (then: sudo systemctl start caddy)"
fi

say "Firewall"
ufw --force default deny incoming >/dev/null
ufw --force default allow outgoing >/dev/null
ufw allow from "$HA_IP" to any port "$PORT" proto tcp comment 'Home Assistant to the gatekeeper' >/dev/null
if [ -n "$READER_IP" ]; then
  ufw allow from "$READER_IP" to any port "$PORT" proto tcp comment 'monitoring dashboard (read only)' >/dev/null
fi
if [ -n "$ADMIN_IP" ]; then
  ufw allow from "$ADMIN_IP" to any port 22 proto tcp comment 'admin SSH' >/dev/null
  ufw allow from "$ADMIN_IP" to "$WEB_IP" port "$WEB_PORT" proto tcp comment 'diagnostics page' >/dev/null
else
  echo "Warning: no --admin-ip, so the diagnostics page isn't reachable from anywhere yet."
  ufw limit 22/tcp comment 'SSH (rate limited; give --admin-ip to allow only your computer)' >/dev/null
  echo "Warning: SSH is open to every address (rate limited). Run again with --admin-ip to allow only your computer."
fi
ufw --force enable >/dev/null
ufw status verbose | sed -n '1,20p'

say "Automatic security updates"
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'APT'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT
systemctl enable --now unattended-upgrades >/dev/null 2>&1 || true

say "SSH logins"
has_key=0
for d in /root /home/*; do [ -s "$d/.ssh/authorized_keys" ] && has_key=1; done
if [ "$HARDEN_SSH" -eq 1 ] && [ "$has_key" -eq 1 ]; then
  cat > /etc/ssh/sshd_config.d/10-aerohive-gatekeeper.conf <<'SSHD'
# Set by the Aerohive gatekeeper installer: keys only, no root login, only your account.
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
X11Forwarding no
AllowAgentForwarding no
AllowTcpForwarding no
MaxAuthTries 3
SSHD
  if [ -n "$ADMIN_USER" ] && [ "$ADMIN_USER" != "root" ]; then
    echo "AllowUsers $ADMIN_USER" >> /etc/ssh/sshd_config.d/10-aerohive-gatekeeper.conf
  fi
  if sshd -t; then
    systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
    echo "SSH now takes keys only, no root login${ADMIN_USER:+, and only the account $ADMIN_USER}."
  else
    rm -f /etc/ssh/sshd_config.d/10-aerohive-gatekeeper.conf
    echo "Warning: SSH settings didn't pass sshd's check, so they were left as they were."
  fi
else
  echo "SSH passwords are still allowed: no SSH key is set up on this machine yet (or --no-ssh-hardening)."
  echo "Add your key to ~/.ssh/authorized_keys and run this script again to switch to keys only."
fi

cat <<DONE

Installed. What's left for you:

 1. Add each device to $CONF/config.toml and its password to $CONF/secrets.toml.
    Leave "allow" empty for read only, or list the kinds of change Home Assistant may make.
 2. Record each device's SSH key:  sudo aerohive-gatekeeper trust --all
 3. Check and start:               sudo aerohive-gatekeeper check && sudo systemctl restart aerohive-gatekeeper
 4. In Home Assistant: Add integration > Aerohive > Through a gatekeeper, address:
      http://$(hostname -I | awk '{print $1}'):$PORT
 5. Give each device a new password that only the gatekeeper knows, and on your router allow
    the devices' SSH from this machine only.
 6. Diagnostics page: https://$WEB_IP:$WEB_PORT (from $ADMIN_IP only).
    $WEB_MSG
    Your browser warns about the certificate the first time: Caddy made it on this machine.
 7. Alerts: set [alerts] url in $CONF/config.toml to your alert device.

Changes of the kinds listed under "approve" wait for you:
    sudo aerohive-gatekeeper pending        sudo aerohive-gatekeeper approve ID
The audit log of every request is /var/log/aerohive-gatekeeper/audit.jsonl.
DONE
