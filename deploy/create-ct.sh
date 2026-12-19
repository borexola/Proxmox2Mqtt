#!/usr/bin/env bash
# One-step setup on a Proxmox VE host: a read-only API token, a small Debian container, Proxmox2Mqtt in it.
# Run as root in the host shell, next to proxmox2mqtt.tar.gz (from the latest release):
#   bash create-ct.sh [proxmox2mqtt.tar.gz]
# Optional settings, as environment variables:
#   CTID=230 STORAGE=local-lvm BRIDGE=vmbr0 PORT=8090 TEMPLATE_STORAGE=local TOKEN_USER=monitor@pve TOKEN_NAME=proxmox2mqtt
# It changes nothing else on the host. Afterwards open the printed address, enter the setup code and choose
# the password; Proxmox VE is already connected, PBS and MQTT can be added under Settings.
set -euo pipefail

TARBALL="${1:-$(dirname "$0")/proxmox2mqtt.tar.gz}"
[[ -f "$TARBALL" ]] || TARBALL="$(dirname "$0")/../proxmox2mqtt.tar.gz"
[[ -f "$TARBALL" ]] || TARBALL="$(dirname "$0")/../dist/proxmox2mqtt.tar.gz"
[[ -f "$TARBALL" ]] || { echo "usage: $0 /path/to/proxmox2mqtt.tar.gz" >&2; exit 1; }
[[ $EUID -eq 0 ]] || { echo "run as root on the Proxmox VE host" >&2; exit 1; }
command -v pct >/dev/null && command -v pveum >/dev/null || { echo "this is not a Proxmox VE host (no pct/pveum)" >&2; exit 1; }

CTID="${CTID:-$(pvesh get /cluster/nextid)}"
STORAGE="${STORAGE:-local-lvm}"
BRIDGE="${BRIDGE:-vmbr0}"
PORT="${PORT:-8090}"
TEMPLATE_STORAGE="${TEMPLATE_STORAGE:-local}"
TOKEN_USER="${TOKEN_USER:-monitor@pve}"
TOKEN_NAME="${TOKEN_NAME:-proxmox2mqtt}"
TOKEN_ID="$TOKEN_USER!$TOKEN_NAME"
HOST_IP="$(ip -4 -o addr show "$BRIDGE" | awk '{print $4}' | cut -d/ -f1 | head -n 1)"
[[ -n "$HOST_IP" ]] || { echo "No IPv4 address on $BRIDGE: set BRIDGE=<bridge with the host's address>" >&2; exit 1; }
pct status "$CTID" >/dev/null 2>&1 && { echo "Container $CTID exists already: choose another with CTID=<id>" >&2; exit 1; }

echo "Container $CTID on $STORAGE, network $BRIDGE (DHCP), web page on port $PORT"
echo "Read-only token $TOKEN_ID (role PVEAuditor on /), Proxmox VE at https://$HOST_IP:8006"
read -rp "Go ahead? [y/N]: " ok
[[ "$ok" =~ ^[yY] ]] || exit 1

echo ">>> read-only user and token"
pveum user list --output-format json | grep -q "\"userid\":\"$TOKEN_USER\"" ||
  pveum user add "$TOKEN_USER" --comment "Proxmox2Mqtt, read-only"
if pveum user token list "$TOKEN_USER" --output-format json | grep -q "\"tokenid\":\"$TOKEN_NAME\""; then
  echo "The token $TOKEN_ID exists already and its secret cannot be read again." >&2
  echo "Remove it (pveum user token remove $TOKEN_USER $TOKEN_NAME) or pick another name with TOKEN_NAME=..." >&2
  exit 1
fi
SECRET="$(pveum user token add "$TOKEN_USER" "$TOKEN_NAME" --privsep 1 --output-format json |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["value"])')"
pveum acl modify / --users "$TOKEN_USER" --tokens "$TOKEN_ID" --roles PVEAuditor

echo ">>> container"
pveam update >/dev/null
TEMPLATE="$(pveam available --section system | awk '/debian-13-standard_.*_amd64/ {print $2}' | sort -V | tail -n 1)"
[[ -n "$TEMPLATE" ]] || { echo "No Debian 13 template in 'pveam available'" >&2; exit 1; }
pveam list "$TEMPLATE_STORAGE" | grep -q "$TEMPLATE" || pveam download "$TEMPLATE_STORAGE" "$TEMPLATE"
ARCH="$(dpkg --print-architecture)"
pct create "$CTID" "$TEMPLATE_STORAGE:vztmpl/$TEMPLATE" --arch "$ARCH" --hostname proxmox2mqtt \
  --unprivileged 1 --features nesting=1 --cores 1 --memory 512 --swap 256 \
  --rootfs "$STORAGE:4" --net0 "name=eth0,bridge=$BRIDGE,ip=dhcp,firewall=1" --onboot 1 --start 1
for _ in $(seq 1 30); do pct exec "$CTID" -- getent hosts deb.debian.org >/dev/null 2>&1 && break; sleep 2; done

echo ">>> settings and program"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
umask 077
python3 - "$TMP/config.toml" "$HOST_IP" "$TOKEN_ID" "$SECRET" "$PORT" <<'EOF'
import json, sys
path, ip, token_id, secret, port = sys.argv[1:]
q = lambda v: json.dumps(v, ensure_ascii=False)
open(path, "w").write(f"""# Proxmox2Mqtt settings: edited on the web page (Settings) or by hand. See config.example.toml.

[pve]
url = {q(f"https://{ip}:8006")}
token_id = {q(token_id)}
token_secret = {q(secret)}
ca_file = "/etc/proxmox2mqtt/pve-root-ca.pem"

[web]
port = {int(port)}
""")
EOF
unset SECRET
pct exec "$CTID" -- mkdir -p /root/proxmox2mqtt /etc/proxmox2mqtt
pct push "$CTID" /etc/pve/pve-root-ca.pem /etc/proxmox2mqtt/pve-root-ca.pem
pct push "$CTID" "$TMP/config.toml" /etc/proxmox2mqtt/config.toml --perms 600
pct push "$CTID" "$TARBALL" /root/proxmox2mqtt.tar.gz
pct exec "$CTID" -- tar -xzf /root/proxmox2mqtt.tar.gz -C /root/proxmox2mqtt
pct exec "$CTID" -- env PROXMOX2MQTT_SETUP=browser PROXMOX2MQTT_WEB_PORT="$PORT" \
  bash -c 'bash /root/proxmox2mqtt/deploy/install.sh /root/proxmox2mqtt/proxmox2mqtt-*.whl'
echo
echo "Done. Container $CTID. Upgrades: push a newer tarball, extract it and run deploy/install.sh again."
