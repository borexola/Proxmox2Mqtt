#!/usr/bin/env bash
# Installs or upgrades Proxmox2Mqtt inside a Debian/Ubuntu machine or LXC container.
#   bash install.sh /root/proxmox2mqtt-<version>-py3-none-any.whl
# First run: the settings are entered in the browser (default) or here in the terminal (secrets without
# echo), and go to /etc/proxmox2mqtt/config.toml. Later runs keep that file and only upgrade the program.
set -euo pipefail

# After an upgrade the folder holds the old wheel too, and "proxmox2mqtt-*.whl" names both: take the newest version.
WHEEL="$(printf '%s\n' "$@" | sort -V | tail -n 1)"
[[ -f "$WHEEL" ]] || { echo "usage: $0 /path/to/proxmox2mqtt-*.whl" >&2; exit 1; }
[[ $# -le 1 ]] || echo "Several wheels given: installing $WHEEL"
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }

CONF_DIR=/etc/proxmox2mqtt
CONF="$CONF_DIR/config.toml"
HERE="$(cd "$(dirname "$0")" && pwd)"

echo ">>> packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv ca-certificates openssl >/dev/null

echo ">>> user and program"
id proxmox2mqtt >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin proxmox2mqtt
mkdir -p /opt/proxmox2mqtt
[[ -x /opt/proxmox2mqtt/venv/bin/pip ]] || python3 -m venv /opt/proxmox2mqtt/venv
/opt/proxmox2mqtt/venv/bin/pip install -q --upgrade pip
/opt/proxmox2mqtt/venv/bin/pip install -q --upgrade --force-reinstall --no-deps "$WHEEL"
/opt/proxmox2mqtt/venv/bin/pip install -q "$WHEEL"
/opt/proxmox2mqtt/venv/bin/proxmox2mqtt --version

# Moving over from the old name (ServerMonitor): settings, CA certificate and password come along, the old
# service and program are removed, and the new program clears the old MQTT topics once (Home Assistant then
# drops the old devices). /etc/servermonitor stays as a backup.
OLD=servermonitor
if [[ ! -f "$CONF" && -f "/etc/$OLD/config.toml" ]]; then
  echo ">>> moving over from $OLD"
  systemctl disable --now "$OLD" 2>/dev/null || true
  mkdir -p "$CONF_DIR"
  cp -a "/etc/$OLD/." "$CONF_DIR/"
  rm -f "$CONF_DIR/.sessions.json" "$CONF_DIR"/config.toml.bak-*
  # Paths and the MQTT topic prefix that still carry the old name.
  sed -i "s#/etc/$OLD/#$CONF_DIR/#g; s#^prefix = \"$OLD\"\$#prefix = \"proxmox2mqtt\"#" "$CONF"
  touch "$CONF_DIR/.clear-old-mqtt"
  chown -R proxmox2mqtt:proxmox2mqtt "$CONF_DIR"  # cp -a kept the old user as owner
  rm -f "/etc/systemd/system/$OLD.service"
  systemctl daemon-reload
  rm -rf "/opt/$OLD"
  echo "Moved. The old settings stay in /etc/$OLD as a backup (remove it, and the user: userdel $OLD, once all is well)."
fi

toml_str() { # quote a value for TOML (JSON's \ud83d\ude00 pairs for characters like emoji are not valid TOML, so those stay as they are)
  python3 -c 'import json,sys; print(json.dumps(sys.argv[1], ensure_ascii=False).replace("\x7f", "\\u007f"))' "$1"
}

pin_fingerprint() { # $1 = https URL, $2 = where to compare it; prints the confirmed fingerprint
  local hostport="${1#https://}"; hostport="${hostport%%/*}"
  local fp
  fp="$(openssl s_client -connect "$hostport" </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256 | cut -d= -f2 || true)"
  [[ -n "$fp" ]] || { echo "Could not read the certificate of $1" >&2; return 1; }
  echo "The certificate fingerprint of $1 is:" >&2
  echo "  $fp" >&2
  echo "Compare it with $2." >&2
  read -rp "Do they match? [y/N]: " ok
  [[ "$ok" =~ ^[yY] ]] || { echo "Stopped: fingerprint not confirmed." >&2; return 1; }
  echo "$fp"
}

write_conf() { # stdin -> $CONF, readable and writable by the service only (the web page saves settings into it)
  mkdir -p "$CONF_DIR"
  umask 077
  cat > "$CONF.new"
  chown proxmox2mqtt:proxmox2mqtt "$CONF.new"
  chmod 600 "$CONF.new"
  mv "$CONF.new" "$CONF"
  umask 022
  echo "Wrote $CONF"
}

HOW="${PROXMOX2MQTT_SETUP:-}"  # "browser" (create-ct.sh): no questions, the settings come from the web page
if [[ "$HOW" == browser ]]; then
  HOW=1
  WEB_PORT="${PROXMOX2MQTT_WEB_PORT:-8090}"
elif [[ ! -f "$CONF" ]]; then
  echo ">>> settings"
  echo "  1) in the browser, after the install (recommended)"
  echo "  2) here, in this terminal"
  read -rp "Where do you want to enter them? [1]: " HOW; HOW="${HOW:-1}"
fi

if [[ ! -f "$CONF" && "$HOW" != 2 ]]; then
  while [[ -z "${WEB_PORT:-}" ]] || ! [[ "$WEB_PORT" =~ ^[0-9]{1,5}$ ]] || (( 10#$WEB_PORT < 1 || 10#$WEB_PORT > 65535 )); do
    read -rp "Web page port [8090]: " WEB_PORT; WEB_PORT="${WEB_PORT:-8090}"
    [[ "$WEB_PORT" =~ ^[0-9]{1,5}$ ]] && (( 10#$WEB_PORT >= 1 && 10#$WEB_PORT <= 65535 )) && break
    echo "The port must be a number from 1 to 65535." >&2
  done
  write_conf <<EOF
# Proxmox2Mqtt settings: edited on the web page (Settings) or by hand. See config.example.toml.

[web]
port = $((10#$WEB_PORT))
EOF
elif [[ ! -f "$CONF" ]]; then
  echo "(Enter keeps the [default])"
  read -rp "Proxmox VE URL [https://192.168.1.10:8006]: " PVE_URL
  PVE_URL="${PVE_URL:-https://192.168.1.10:8006}"
  read -rp "API token id [monitor@pve!proxmox2mqtt]: " TOKEN_ID
  TOKEN_ID="${TOKEN_ID:-monitor@pve!proxmox2mqtt}"
  read -rsp "API token secret (not shown): " TOKEN_SECRET; echo
  CA_LINE='ca_file = ""'
  FP_LINE='fingerprint = ""'
  if [[ -f "$CONF_DIR/pve-root-ca.pem" ]]; then
    CA_LINE="ca_file = \"$CONF_DIR/pve-root-ca.pem\""
    echo "Using Proxmox's CA from $CONF_DIR/pve-root-ca.pem"
  else
    FP="$(pin_fingerprint "$PVE_URL" "the 'fingerprint' of pve-ssl.pem in 'pvenode cert info' on the host")"
    FP_LINE="fingerprint = \"$FP\""
  fi

  read -rp "Proxmox Backup Server URL, e.g. https://192.168.1.11:8007 (empty = skip): " PBS_URL
  PBS_BLOCK=""
  if [[ -n "$PBS_URL" ]]; then
    read -rp "PBS token id [monitor@pbs!proxmox2mqtt]: " PBS_ID
    PBS_ID="${PBS_ID:-monitor@pbs!proxmox2mqtt}"
    read -rsp "PBS token secret (not shown): " PBS_SECRET; echo
    PBS_FP="$(pin_fingerprint "$PBS_URL" "'proxmox-backup-manager cert info' on the PBS (or its dashboard's Show Fingerprint)")"
    PBS_BLOCK="
[pbs]
url = $(toml_str "$PBS_URL")
token_id = $(toml_str "$PBS_ID")
token_secret = $(toml_str "$PBS_SECRET")
fingerprint = \"$PBS_FP\"
name = \"pbs\""
  fi

  read -rp "MQTT broker host (Home Assistant's IP; empty = off): " MQTT_HOST
  while :; do # anything but a number would make the settings file unreadable
    read -rp "MQTT port [1883]: " MQTT_PORT; MQTT_PORT="${MQTT_PORT:-1883}"
    [[ "$MQTT_PORT" =~ ^[0-9]{1,5}$ ]] && (( 10#$MQTT_PORT >= 1 && 10#$MQTT_PORT <= 65535 )) && break
    echo "The MQTT port must be a number from 1 to 65535." >&2
  done
  MQTT_PORT=$((10#$MQTT_PORT))
  read -rp "MQTT username: " MQTT_USER
  read -rsp "MQTT password (not shown): " MQTT_PASS; echo

  while :; do
    read -rp "Web page port [8090] (0 = no web page): " WEB_PORT; WEB_PORT="${WEB_PORT:-8090}"
    [[ "$WEB_PORT" =~ ^[0-9]{1,5}$ ]] && (( 10#$WEB_PORT <= 65535 )) && break
    echo "The port must be a number from 0 to 65535." >&2
  done
  WEB_PORT=$((10#$WEB_PORT))

  write_conf <<EOF
# Proxmox2Mqtt settings: see config.example.toml in the source for every option.
poll = 10
disk_poll = 600
storage_warn_percent = 90
disk_temp_warn = 55
ssd_temp_warn = 70
cpu_temp_warn = 90
backup_max_age_hours = 36
sensors = "auto"

[pve]
url = $(toml_str "$PVE_URL")
token_id = $(toml_str "$TOKEN_ID")
token_secret = $(toml_str "$TOKEN_SECRET")
verify_tls = true
$CA_LINE
$FP_LINE
$PBS_BLOCK

[mqtt]
host = $(toml_str "$MQTT_HOST")
port = $MQTT_PORT
username = $(toml_str "$MQTT_USER")
password = $(toml_str "$MQTT_PASS")
prefix = "proxmox2mqtt"
discovery = "homeassistant"

[web]
port = $WEB_PORT
EOF
  unset TOKEN_SECRET MQTT_PASS PBS_SECRET
fi
# The service owns its settings folder: the web page saves settings and the password there.
chown proxmox2mqtt:proxmox2mqtt "$CONF_DIR" "$CONF" && chmod 700 "$CONF_DIR" && chmod 600 "$CONF"
# The CA certificate was copied in by root: make sure the service user can read it (it is public).
if [[ -f "$CONF_DIR/pve-root-ca.pem" ]]; then
  chown root:proxmox2mqtt "$CONF_DIR/pve-root-ca.pem" && chmod 644 "$CONF_DIR/pve-root-ca.pem"
fi

echo ">>> test read (as the service user)"
if ! runuser -u proxmox2mqtt -- env PROXMOX2MQTT_CONFIG="$CONF" /opt/proxmox2mqtt/venv/bin/proxmox2mqtt check >/dev/null; then
  echo "Not reading Proxmox yet: finish or fix the settings on the web page (Settings)." >&2
fi

echo ">>> service"
install -m 644 "$HERE/proxmox2mqtt.service" /etc/systemd/system/proxmox2mqtt.service
systemctl daemon-reload
systemctl enable proxmox2mqtt
systemctl restart proxmox2mqtt
# Wait for this start's own log (not an earlier one's) to say where the page is.
INV="$(systemctl show -p InvocationID --value proxmox2mqtt)"
for _ in $(seq 1 30); do
  journalctl _SYSTEMD_INVOCATION_ID="$INV" --no-pager -o cat 2>/dev/null | grep -q "Web dashboard on\|Not monitoring yet\|Settings:" && break
  sleep 1
done
systemctl --no-pager --lines=8 status proxmox2mqtt || true
WEB_PORT_NOW="$(runuser -u proxmox2mqtt -- env PROXMOX2MQTT_CONFIG="$CONF" /opt/proxmox2mqtt/venv/bin/python -c 'from proxmox2mqtt.config import load; print(load().web_port)' 2>/dev/null || true)"
if [[ -n "$WEB_PORT_NOW" && "$WEB_PORT_NOW" != 0 ]]; then
  for ip in $(hostname -I); do [[ "$ip" == *:* ]] || echo "Web page: http://$ip:$WEB_PORT_NOW/"; done
  CODE="$(journalctl _SYSTEMD_INVOCATION_ID="$INV" --no-pager -o cat 2>/dev/null | grep -o 'setup code [A-Z0-9-]*' | tail -n 1 | cut -d' ' -f3 || true)"
  [[ -z "$CODE" ]] || echo "First start: open it and enter the setup code $CODE to choose the admin password."
fi
