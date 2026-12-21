"""Settings: an optional TOML file, overridden by PROXMOX2MQTT_* environment variables.

The file is found at $PROXMOX2MQTT_CONFIG, else ~/.config/proxmox2mqtt/config.toml. Every
setting below works in the file (flat keys) and as PROXMOX2MQTT_<NAME> in the environment,
for example PROXMOX2MQTT_PVE_URL or PROXMOX2MQTT_MQTT_HOST.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

ENV_PREFIX = "PROXMOX2MQTT_"
TOKEN_ID = re.compile(r"^[^@!\s]+@[^@!\s]+![A-Za-z0-9._-]+$")


class ConfigError(ValueError):
    pass


@dataclass
class Config:
    # Proxmox VE API, read-only token (role PVEAuditor)
    pve_url: str = ""  # https://pve.example:8006
    pve_token_id: str = ""  # monitor@pve!proxmox2mqtt
    pve_token_secret: str = ""
    pve_verify_tls: bool = True
    pve_ca_file: str = ""  # trust this CA (PEM) instead of the system store
    pve_fingerprint: str = ""  # or pin the server certificate's SHA-256 fingerprint (as shown in the PVE GUI)
    pve_timeout: float = 15.0

    # Proxmox Backup Server, optional (off while pbs_url is empty); token with the Audit role only
    pbs_url: str = ""  # https://pbs.example:8007
    pbs_token_id: str = ""  # monitor@pbs!proxmox2mqtt
    pbs_token_secret: str = ""
    pbs_verify_tls: bool = True
    pbs_ca_file: str = ""
    pbs_fingerprint: str = ""  # SHA-256, shown on the PBS dashboard ("Show Fingerprint")
    pbs_name: str = "pbs"  # how it is called in Home Assistant

    poll: float = 10.0  # seconds between status reads (Proxmox refreshes its status about every 10 s)
    live_poll: float = 2.0  # seconds between quick host reads for the web page only (CPU, memory, sensors); 0 = off
    slow_poll: float = 300.0  # seconds between guest config, snapshot and guest agent reads
    backup_poll: float = 900.0  # seconds between backup list reads
    disk_poll: float = 600.0  # seconds between physical disk (SMART), update and certificate reads
    backup_max_age_hours: float = 36.0  # notify when a backed-up guest's newest backup is older
    cert_warn_days: float = 14.0  # notify when the node certificate expires within this many days
    pressure_warn: float = 50.0  # notify when a guest stalls this % of the time on CPU, IO or memory
    storage_warn_percent: float = 90.0  # notify when a storage gets this full
    disk_temp_warn: float = 55.0  # °C, notify when a hard drive gets this hot
    ssd_temp_warn: float = 70.0  # °C, the same for SSDs and NVMe drives (they run hotter; most throttle at 70-80)
    cpu_temp_warn: float = 90.0  # °C, notify when the CPU package gets this hot
    disk_wear_warn: float = 90.0  # notify when an SSD has used this % of its rated life
    fan_stop_warn: bool = True  # notify when a fan that was turning stops (off for fans that stop on purpose)
    smart_details: bool = True  # read each disk's SMART report (temperature, sectors, wear) every disk_poll
    # Host sensors (temperatures, fans, CPU power, Intel iGPU) from /sys. Works on the Proxmox host
    # or in a container on it. auto: on when /sys has sensors. sensors_node: the node they belong to
    # (empty: the only node, or the node whose name matches this machine's hostname).
    sensors: str = "auto"  # auto | on | off
    sensors_node: str = ""
    sysfs_root: str = "/sys"
    include_templates: bool = False

    # MQTT; off while mqtt_host is empty
    mqtt_host: str = ""
    mqtt_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""
    mqtt_tls: bool = False
    mqtt_prefix: str = "proxmox2mqtt"
    mqtt_discovery: str = "homeassistant"  # empty: no Home Assistant discovery

    # Web dashboard (read-only page with the same data); off when web_port is 0
    web_port: int = 8090
    web_host: str = "0.0.0.0"  # 127.0.0.1 keeps it on this machine only
    web_username: str = "admin"
    web_password: str = ""  # plain password (old style); the page sets web_password_hash instead
    web_password_hash: str = ""  # scrypt hash, written when the password is set on the page
    # Single sign-on with OpenID Connect (authentik, Keycloak ...); on when web_oidc_issuer is set
    web_public_url: str = ""  # the address people open, e.g. https://proxmox2mqtt.example.com; redirect URI = <this>/auth/callback
    web_oidc_issuer: str = ""  # e.g. https://auth.example.com/application/o/proxmox2mqtt/
    web_oidc_client_id: str = ""
    web_oidc_client_secret: str = ""  # empty for a public client (PKCE only)
    web_oidc_allowed_users: str = ""  # comma-separated usernames (preferred_username); empty: anyone the provider lets in
    web_oidc_allowed_groups: str = ""  # comma-separated group names; a user in any of them is let in
    web_session_hours: int = 12
    # Reverse proxies (IP addresses, comma-separated) whose X-Forwarded-For / X-Forwarded-Host are believed:
    # wrong-password limits then count the real client, not the proxy.
    web_trusted_proxies: str = ""

    log_level: str = "INFO"
    update_check: bool = True  # ask GitHub twice a day whether a newer release exists (the page shows a banner)

    def check(self) -> None:
        problems = []
        if not self.pve_url.startswith(("https://", "http://")):
            problems.append("pve_url must start with https:// (e.g. https://192.0.2.2:8006)")
        if not TOKEN_ID.match(self.pve_token_id):
            problems.append("pve_token_id must look like user@realm!tokenname")
        if not self.pve_token_secret:
            problems.append("pve_token_secret is empty")
        if self.pve_fingerprint and len(_fingerprint_hex(self.pve_fingerprint)) != 64:
            problems.append("pve_fingerprint must be a SHA-256 fingerprint (32 bytes, hex)")
        if self.pbs_url:
            if not self.pbs_url.startswith(("https://", "http://")):
                problems.append("pbs_url must start with https:// (e.g. https://192.0.2.3:8007)")
            if not TOKEN_ID.match(self.pbs_token_id):
                problems.append("pbs_token_id must look like user@realm!tokenname")
            if not self.pbs_token_secret:
                problems.append("pbs_token_secret is empty")
            if self.pbs_fingerprint and len(_fingerprint_hex(self.pbs_fingerprint)) != 64:
                problems.append("pbs_fingerprint must be a SHA-256 fingerprint (32 bytes, hex)")
            if self.pbs_ca_file and not Path(self.pbs_ca_file).is_file():
                problems.append(f"pbs_ca_file {self.pbs_ca_file} does not exist")
        if self.pve_ca_file and not Path(self.pve_ca_file).is_file():
            problems.append(f"pve_ca_file {self.pve_ca_file} does not exist")
        if self.poll < 5:
            problems.append("poll must be at least 5 seconds")
        if self.live_poll and not 1 <= self.live_poll:
            problems.append("live_poll must be 0 (off) or at least 1 second")
        if self.pve_timeout <= 0:
            problems.append("pve_timeout must be more than 0 seconds")
        if not 0 < self.mqtt_port < 65536:
            problems.append("mqtt_port must be between 1 and 65535")
        if not 0 <= self.web_port < 65536:
            problems.append("web_port must be between 1 and 65535, or 0 for no dashboard")
        if self.web_oidc_issuer:
            if not self.web_oidc_issuer.startswith("https://"):
                problems.append("web_oidc_issuer must start with https://")
            if not self.web_oidc_client_id:
                problems.append("web_oidc_client_id is empty")
            if not self.web_public_url.startswith(("https://", "http://")):
                problems.append("web_public_url must be set (e.g. https://proxmox2mqtt.example.com) when web_oidc_issuer is")
        if self.web_session_hours < 1:
            problems.append("web_session_hours must be at least 1")
        if not 0 < self.storage_warn_percent <= 100:
            problems.append("storage_warn_percent must be between 0 and 100")
        if self.sensors not in ("auto", "on", "off"):
            problems.append("sensors must be auto, on or off")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", self.mqtt_prefix):
            problems.append("mqtt_prefix may only contain letters, digits, _ and -")
        # The discovery prefix becomes part of topic names: no wildcards, no empty levels.
        if self.mqtt_discovery and not re.fullmatch(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*", self.mqtt_discovery):
            problems.append("mqtt_discovery may only contain letters, digits, _ and -, with / between levels")
        if problems:
            raise ConfigError("; ".join(problems))

    def fingerprint_bytes(self) -> bytes | None:
        return bytes.fromhex(_fingerprint_hex(self.pve_fingerprint)) if self.pve_fingerprint else None

    def pbs_fingerprint_bytes(self) -> bytes | None:
        return bytes.fromhex(_fingerprint_hex(self.pbs_fingerprint)) if self.pbs_fingerprint else None

    def redacted(self) -> dict[str, object]:
        out: dict[str, object] = {}
        for f in fields(self):
            value = getattr(self, f.name)
            out[f.name] = "***" if f.name in SECRETS and value else value
        return out


SECRETS = {"pve_token_secret", "pbs_token_secret", "mqtt_password", "web_password", "web_password_hash", "web_oidc_client_secret"}


def _fingerprint_hex(text: str) -> str:
    return re.sub(r"[^0-9a-fA-F]", "", text).lower()


def _convert(kind: type | str, raw: object, name: str) -> object:
    kind = {"bool": bool, "int": int, "float": float, "str": str}.get(kind, kind) if isinstance(kind, str) else kind
    try:
        if kind is bool:
            if isinstance(raw, bool):
                return raw
            text = str(raw).strip().lower()
            if text in ("1", "true", "yes", "on"):
                return True
            if text in ("0", "false", "no", "off", ""):
                return False
            raise ValueError
        if kind is int:
            return int(str(raw).strip())
        if kind is float:
            return float(str(raw).strip())
        if isinstance(raw, list):  # allowed_users = ["a", "b"] in TOML
            return ",".join(str(x) for x in raw)
        return str(raw)
    except ValueError:
        raise ConfigError(f"{name}: cannot read {raw!r} as {kind.__name__}") from None


def config_path() -> Path:
    explicit = os.environ.get(ENV_PREFIX + "CONFIG")
    if explicit:
        return Path(explicit)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "proxmox2mqtt" / "config.toml"


def load(path: Path | None = None, environ: dict[str, str] | None = None) -> Config:
    env = os.environ if environ is None else environ
    path = path or config_path()
    values: dict[str, object] = {}
    if path.is_file():
        try:
            with path.open("rb") as fh:
                data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path}: not valid TOML: {exc}") from None
        # Accept both flat keys and [pve] / [mqtt] tables (pve.url -> pve_url).
        for key, value in data.items():
            if isinstance(value, dict):
                for sub, v in value.items():
                    values[f"{key}_{sub}"] = v
            else:
                values[key] = value
    known = {f.name: f.type for f in fields(Config)}
    unknown = sorted(set(values) - set(known))
    if unknown:
        raise ConfigError(f"{path}: unknown settings {', '.join(unknown)}")
    for name in known:
        raw = env.get(ENV_PREFIX + name.upper())
        if raw is not None:
            values[name] = raw
    cfg = Config(**{k: _convert(known[k], v, k) for k, v in values.items()})
    return cfg
