"""Settings edited from the web page: what can be edited, writing the TOML file, the dashboard password.

The page never receives a secret: it only learns whether one is set. A secret left empty on save keeps its
value. Settings given as PROXMOX2MQTT_* environment variables win over the file, so the page shows them
as locked. Saving writes the file atomically (temporary file, then rename) and keeps its permissions.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import tempfile
from dataclasses import fields
from pathlib import Path

from .config import ENV_PREFIX, SECRETS, Config, ConfigError

# (group, [(name, label, help)]). Only these can be changed from the page.
GROUPS: list[tuple[str, list[tuple[str, str, str]]]] = [
    ("Proxmox VE", [
        ("pve_url", "URL", "https://<host>:8006"),
        ("pve_token_id", "API token ID", "user@realm!token, with the PVEAuditor role on / (user and token)"),
        ("pve_token_secret", "API token secret", ""),
        ("pve_verify_tls", "Verify the certificate", "Turn off only on a trusted network"),
        ("pve_ca_file", "CA file", "e.g. /etc/proxmox2mqtt/pve-root-ca.pem (a copy of /etc/pve/pve-root-ca.pem)"),
        ("pve_fingerprint", "Certificate fingerprint", "SHA-256; pins the certificate instead of a CA"),
    ]),
    ("Proxmox Backup Server", [
        ("pbs_url", "URL", "https://<host>:8007; empty = off"),
        ("pbs_token_id", "API token ID", "user@realm!token with the Audit role on /"),
        ("pbs_token_secret", "API token secret", ""),
        ("pbs_verify_tls", "Verify the certificate", ""),
        ("pbs_ca_file", "CA file", ""),
        ("pbs_fingerprint", "Certificate fingerprint", "proxmox-backup-manager cert info"),
        ("pbs_name", "Name", "How it is shown"),
    ]),
    ("MQTT and Home Assistant", [
        ("mqtt_host", "Broker host", "Empty = MQTT off"),
        ("mqtt_port", "Port", ""),
        ("mqtt_username", "Username", ""),
        ("mqtt_password", "Password", ""),
        ("mqtt_tls", "TLS", ""),
        ("mqtt_prefix", "Topic prefix", ""),
        ("mqtt_discovery", "Discovery prefix", "Home Assistant's; empty = no discovery"),
    ]),
    ("Alerts", [
        ("storage_warn_percent", "Storage full at (%)", "Storages, pools, datastores, root disks, guest file systems"),
        ("cpu_temp_warn", "CPU hot at (°C)", ""),
        ("disk_temp_warn", "Hard drive hot at (°C)", "Also SATA drives the host reports"),
        ("ssd_temp_warn", "SSD / NVMe hot at (°C)", "They run warmer than hard drives; most slow down at 70-80 °C"),
        ("disk_wear_warn", "SSD worn at (% of rated life used)", ""),
        ("backup_max_age_hours", "Backup too old after (hours)", ""),
        ("cert_warn_days", "Certificate warning (days before expiry)", ""),
        ("pressure_warn", "Pressure warning (% of time stalled)", ""),
        ("fan_stop_warn", "Warn when a fan stops", "Off for fans that stop on purpose"),
    ]),
    ("Reading", [
        ("poll", "Status every (s)", "At least 5; Proxmox refreshes most values about every 10 s"),
        ("live_poll", "Live host values every (s)", "Web page only: host CPU, memory, load and sensors between status reads. 0 = off; MQTT keeps the status rate"),
        ("slow_poll", "Guest details every (s)", "Configs, snapshots, guest agent"),
        ("backup_poll", "Backups every (s)", ""),
        ("disk_poll", "Disks, updates, certificates every (s)", "SMART reads can wake sleeping disks"),
        ("smart_details", "Read SMART details", ""),
        ("sensors", "Host sensors", "auto, on or off"),
        ("sensors_node", "Sensors belong to node", "Empty = the only node, or the one named like this machine"),
        ("include_templates", "Include templates", ""),
    ]),
    ("Web dashboard", [
        ("web_port", "Port", "0 turns the dashboard off (then only the config file can turn it back on)"),
        ("web_host", "Listen on", "0.0.0.0 = every address; 127.0.0.1 = this machine only"),
        ("web_trusted_proxies", "Trusted reverse proxies", "Comma-separated IP addresses of your HTTPS proxy; their X-Forwarded-For is believed"),
        ("web_session_hours", "Stay signed in (hours)", ""),
        ("web_public_url", "Public URL", "The address people open; needed for single sign-on"),
        ("web_oidc_issuer", "Single sign-on issuer", "OpenID Connect, e.g. https://auth.example.com/application/o/proxmox2mqtt/"),
        ("web_oidc_client_id", "Client ID", ""),
        ("web_oidc_client_secret", "Client secret", ""),
        ("web_oidc_allowed_users", "Allowed usernames", "Comma-separated; empty = whoever the provider lets in"),
        ("web_oidc_allowed_groups", "Allowed groups", "Comma-separated"),
    ]),
    ("Other", [
        ("log_level", "Log level", "DEBUG, INFO, WARNING or ERROR"),
        ("update_check", "Check for new releases", "Asks GitHub twice a day and shows a banner here; nothing about this install is sent"),
    ]),
]
EDITABLE = {name for _, items in GROUPS for name, _, _ in items}
SECTIONS = ("pve", "pbs", "mqtt", "web")  # written as [pve] url = ... and so on


# ---- password -------------------------------------------------------------------------------------------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$16384$8$1$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, digest = stored.split("$")
        if kind != "scrypt":
            return False
        want = base64.b64decode(digest)
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=len(want))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


# ---- what the page sees -------------------------------------------------------------------------------

def from_env(environ: dict[str, str] | None = None) -> set[str]:
    env = os.environ if environ is None else environ
    return {f.name for f in fields(Config) if ENV_PREFIX + f.name.upper() in env}


def describe(cfg: Config, environ: dict[str, str] | None = None) -> dict:
    """The settings for the page: values (secrets only as set / not set), types, labels, locks."""
    kinds = {f.name: f.type for f in fields(Config)}
    locked = from_env(environ)
    groups = []
    for title, items in GROUPS:
        out = []
        for name, label, help_ in items:
            value = getattr(cfg, name)
            secret = name in SECRETS
            out.append({
                "name": name, "label": label, "help": help_, "type": str(kinds[name]).replace("<class '", "").replace("'>", ""),
                "secret": secret, "value": None if secret else value, "set": bool(value) if secret else None,
                "locked": name in locked,
            })
        groups.append({"title": title, "settings": out})
    return {"groups": groups}


# ---- saving ----------------------------------------------------------------------------------------------

def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    # JSON strings are TOML basic strings, except that TOML wants DEL escaped and no surrogate pairs.
    return json.dumps(str(value), ensure_ascii=False).replace("\x7f", "\\u007f")


def read_file(path: Path) -> dict[str, object]:
    """The settings the file itself holds, as flat names (pve_url ...). Missing file: none."""
    import tomllib

    path = Path(path)
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: not valid TOML: {exc}") from None
    from .config import _convert

    kinds = {f.name: f.type for f in fields(Config)}
    flat: dict[str, object] = {}
    for key, value in data.items():
        if isinstance(value, dict):
            for sub, v in value.items():
                flat[f"{key}_{sub}"] = v
        else:
            flat[key] = value
    # The same conversion as loading: a TOML list (allowed_users = ["a", "b"]) becomes "a,b", so it is
    # written back as the same setting and not as the text of a Python list.
    return {k: _convert(kinds[k], v, k) for k, v in flat.items() if k in kinds}


def render(values: dict[str, object]) -> str:
    """A settings file holding these values, in the order of Config, with [pve] [pbs] [mqtt] [web] sections."""
    top: list[str] = []
    sections: dict[str, list[str]] = {s: [] for s in SECTIONS}
    for f in fields(Config):
        if f.name not in values:
            continue
        line_value = _toml_value(values[f.name])
        prefix, _, rest = f.name.partition("_")
        if prefix in sections and rest:
            sections[prefix].append(f"{rest} = {line_value}")
        else:
            top.append(f"{f.name} = {line_value}")
    out = ["# Proxmox2Mqtt settings: edited by the web page (Settings) or by hand. See config.example.toml.", *top]
    for name in SECTIONS:
        if sections[name]:
            out += ["", f"[{name}]", *sections[name]]
    return "\n".join(out) + "\n"


def apply(cfg: Config, changes: dict, path: Path, *, environ: dict[str, str] | None = None,
          internal: bool = False, check: bool = True) -> tuple[Config, dict[str, object]]:
    """Check the page's changes. Returns the new settings and what the file should then hold.

    Only the file's own values and the changes are written, never values that come from the environment.
    internal: a change made by the program itself (the password hash), not limited to EDITABLE.
    """
    from .config import _convert  # the same conversion the file and the environment use

    kinds = {f.name: f.type for f in fields(Config)}
    locked = from_env(environ)
    values = {f.name: getattr(cfg, f.name) for f in fields(Config)}
    file_values = read_file(path)
    for name, raw in changes.items():
        if name not in kinds or (not internal and name not in EDITABLE):
            raise ConfigError(f"{name} cannot be changed from the page")
        if name in locked:
            raise ConfigError(f"{name} is set by the environment variable {ENV_PREFIX}{name.upper()}")
        if not internal and name in SECRETS and raw in ("", None):
            continue  # empty secret field: keep the current one
        if not isinstance(raw, (str, int, float, bool)):
            raise ConfigError(f"{name}: not a plain value")
        if isinstance(raw, str) and ("\n" in raw or "\r" in raw or len(raw) > 2000):
            raise ConfigError(f"{name}: too long or more than one line")
        value = _convert(kinds[name], raw, name)
        values[name] = value
        file_values[name] = value
    new = Config(**values)
    if check:
        new.check()
    return new, file_values


def save(file_values: dict[str, object], path: Path) -> None:
    """Write the settings file atomically, keeping its permissions (new file: readable by its owner only)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".toml", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(render(file_values))
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
