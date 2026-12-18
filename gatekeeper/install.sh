#!/usr/bin/env bash
# Install or upgrade the Aerohive gatekeeper on Ubuntu Server 24.04 LTS or newer, e.g. a Proxmox VM.
#
#   sudo ./install.sh --ha-ip 10.10.10.20 [--admin-ip 10.10.10.41] [--port 8443] [--no-ssh-hardening]
#
# Run it from a copy of the repository. It changes this machine only: it installs the service,
# makes its TLS certificate and token, turns on the firewall (the API only from Home Assistant,
# SSH only from your admin computer), automatic security updates, and key-only SSH logins when
# you already have an SSH key here. Your network devices are not touched.
set -euo pipefail
umask 027

APP=/opt/aerohive-gatekeeper
CONF=/etc/aerohive-gatekeeper
SVC_USER=aerohive-gk
PORT=8443
HA_IP=""
ADMIN_IP=""
HARDEN_SSH=1
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

say() { printf '\n== %s\n' "$*"; }
die() { printf 'Stopped: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --ha-ip) HA_IP="${2:-}"; shift 2 ;;
    --admin-ip) ADMIN_IP="${2:-}"; shift 2 ;;
    --port) PORT="${2:-}"; shift 2 ;;
    --no-ssh-hardening) HARDEN_SSH=0; shift ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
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

say "Packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3 python3-venv openssl ufw unattended-upgrades

say "Service user and folders"
id -u "$SVC_USER" >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$SVC_USER"
install -d -o root -g root -m 0755 "$APP" "$APP/app"
install -d -o root -g "$SVC_USER" -m 0750 "$CONF" "$CONF/tls"
install -d -o root -g root -m 0700 "$CONF/keys"

say "Python environment"
[ -x "$APP/venv/bin/python" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q --upgrade "aiohttp>=3.9,<4" "asyncssh>=2.21,<3"

say "Gatekeeper code (owned by root, read-only for the service)"
rm -rf "$APP/app.new" && install -d -m 0755 "$APP/app.new/aerohive_core"
cp -r "$SRC/gatekeeper/aerohive_gatekeeper" "$APP/app.new/"
for m in client commands parsers guard openwrt; do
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
  sed "s/HA_ADDRESS/$HA_IP/; s/^port = 8443/port = $PORT/" "$SRC/gatekeeper/config.example.toml" > "$CONF/config.toml"
  echo "Made $CONF/config.toml: add your devices there."
else
  echo "Kept your $CONF/config.toml."
fi
chown root:"$SVC_USER" "$CONF/config.toml"; chmod 0640 "$CONF/config.toml"
if [ ! -f "$CONF/secrets.toml" ]; then
  cp "$SRC/gatekeeper/secrets.example.toml" "$CONF/secrets.toml"
  echo "Made $CONF/secrets.toml: put the device passwords there."
fi
chown root:root "$CONF/secrets.toml"; chmod 0600 "$CONF/secrets.toml"
[ -f "$CONF/known_hosts" ] || : > "$CONF/known_hosts"
chown root:"$SVC_USER" "$CONF/known_hosts"; chmod 0644 "$CONF/known_hosts"

say "TLS certificate"
if [ ! -f "$CONF/tls/cert.pem" ]; then
  SAN="DNS:$(hostname)"
  for ip in $(hostname -I); do SAN="$SAN,IP:$ip"; done
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 \
    -subj "/CN=aerohive-gatekeeper" -addext "subjectAltName=$SAN" \
    -keyout "$CONF/tls/key.pem" -out "$CONF/tls/cert.pem" 2>/dev/null
fi
chown root:"$SVC_USER" "$CONF/tls/key.pem" "$CONF/tls/cert.pem"
chmod 0640 "$CONF/tls/key.pem"; chmod 0644 "$CONF/tls/cert.pem"

TOKEN_MSG="Kept the existing token (make a new one with: sudo aerohive-gatekeeper token)."
if [ ! -f "$CONF/token.sha256" ]; then
  TOKEN_MSG="$(aerohive-gatekeeper token | tail -n 1)"
fi
chown root:"$SVC_USER" "$CONF/token.sha256"; chmod 0640 "$CONF/token.sha256"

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

say "Firewall"
ufw --force default deny incoming >/dev/null
ufw --force default allow outgoing >/dev/null
ufw allow from "$HA_IP" to any port "$PORT" proto tcp comment 'Home Assistant to the gatekeeper' >/dev/null
if [ -n "$ADMIN_IP" ]; then
  ufw allow from "$ADMIN_IP" to any port 22 proto tcp comment 'admin SSH' >/dev/null
else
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
# Set by the Aerohive gatekeeper installer: keys only, no root login.
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
X11Forwarding no
AllowAgentForwarding no
AllowTcpForwarding no
MaxAuthTries 3
SSHD
  if sshd -t; then
    systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
    echo "SSH now takes keys only, and no root login."
  else
    rm -f /etc/ssh/sshd_config.d/10-aerohive-gatekeeper.conf
    echo "Warning: SSH settings didn't pass sshd's check, so they were left as they were."
  fi
else
  echo "SSH passwords are still allowed: no SSH key is set up on this machine yet (or --no-ssh-hardening)."
  echo "Add your key to ~/.ssh/authorized_keys and run this script again to switch to keys only."
fi

FP="$(aerohive-gatekeeper fingerprint)"
cat <<DONE

Installed. What's left for you:

 1. Add each device to $CONF/config.toml and its password to $CONF/secrets.toml.
    Leave "allow" empty for read only, or list the kinds of change Home Assistant may make.
 2. Record each device's SSH key:  sudo aerohive-gatekeeper trust --all
 3. Check and start:               sudo aerohive-gatekeeper check && sudo systemctl restart aerohive-gatekeeper
 4. In Home Assistant: Add integration > Aerohive > Through a gatekeeper, and enter
      Address:      https://$(hostname -I | awk '{print $1}'):$PORT
      Token:        $TOKEN_MSG
      Fingerprint:  $FP
 5. Give each device a new password that only the gatekeeper knows, and on your router allow
    the devices' SSH from this machine only.

The audit log of every request is /var/log/aerohive-gatekeeper/audit.jsonl.
DONE
