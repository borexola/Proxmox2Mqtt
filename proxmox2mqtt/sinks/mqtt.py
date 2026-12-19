"""MQTT sink with Home Assistant discovery.

Topics, with the default prefix (all retained except events):
  proxmox2mqtt/status                     online | offline (also the last will)
  proxmox2mqtt/api                        online | offline: did the last Proxmox read work
  proxmox2mqtt/node/<node>                JSON: node status and load
  proxmox2mqtt/guest/<vmid>               JSON: one VM or container
  proxmox2mqtt/storage/<node>_<storage>   JSON: one storage
  proxmox2mqtt/disk/<node>_<serial>       JSON: one physical disk (SMART health, wear)
  proxmox2mqtt/events                     JSON notifications, not retained

Home Assistant gets one device per node (with its storages and disks), one per VM or container,
and a "Proxmox2Mqtt" device with the API connection and an event entity for the notifications.

This sink takes no commands. It listens to two things only, and neither can reach Proxmox: Home
Assistant's birth message (to announce everything again) and its own status topic (to say "online"
again when the broker delivers the last will of an earlier, dead connection after this one came up).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

import aiomqtt

from .. import __version__
from ..config import Config, config_path
from ..events import EVENT_TYPES, Event
from ..model import Disk, Guest, Node, Pbs, Snapshot, Storage, ThinPool, ZfsPool, percent
from ..sensors import COUNT, CURRENT, FAN, FREQUENCY, GAUGE, PERCENT, POWER, TEMPERATURE, UNITS, VOLTAGE

log = logging.getLogger("proxmox2mqtt.mqtt")
RETRY_SECONDS = 10
COLLECT_RETAINED_SECONDS = 2.0
OLD_PREFIX = "server" + "monitor"  # this program's old name, before Proxmox2Mqtt
OLD_NAME_MARKER = ".clear-old-mqtt"  # written by install.sh when it moves an old install over
MAX_QUEUED_EVENTS = 500
SENSOR_STYLE = {
    TEMPERATURE: {"device_class": "temperature"},
    FAN: {"icon": "mdi:fan"},
    POWER: {"device_class": "power"},
    PERCENT: {"icon": "mdi:expansion-card"},
    FREQUENCY: {"device_class": "frequency"},
    VOLTAGE: {"device_class": "voltage"},
    CURRENT: {"device_class": "current"},
    COUNT: {"icon": "mdi:counter"},
    GAUGE: {"icon": "mdi:alert-circle-outline"},
}
JOB_LABELS = {"gc": "Garbage collection", "verify": "Verify", "prune": "Prune", "sync": "Sync", "tape": "Tape backup"}
MIB = 1024 * 1024
GIB = 1024 * MIB


def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_") or "x"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def _num(field: str, factor: float = 1, digits: int = 1) -> str:
    """Template: value_json.<field>, scaled, or None (Home Assistant shows 'unknown')."""
    expr = f"value_json.{field}" if factor == 1 else f"(value_json.{field} / {factor})"
    return f"{{{{ ({expr}) | round({digits}) if value_json.{field} is not none else None }}}}"


class MqttSink:
    name = "mqtt"

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.p = cfg.mqtt_prefix
        self.disc = cfg.mqtt_discovery
        self.snapshot: Snapshot | None = None
        self.api_ok = False
        self.changed = asyncio.Event()
        self._sent: dict[str, str] = {}  # what the broker holds from us: topic -> payload
        self._events: deque[Event] = deque(maxlen=MAX_QUEUED_EVENTS)
        self._boot: dict[str, float] = {}  # object -> boot time, kept steady between reads
        # Entities that exist only when there is a value (a disk's temperature, a VM's file systems, a host
        # sensor): once announced they stay, so one missed value does not delete the entity in Home Assistant.
        self._kept: dict[str, dict[str, tuple]] = {}  # owner (node_pve, guest_103, disk_...) -> {entity: details}
        self._client: aiomqtt.Client | None = None
        self._closing = False

    # ---- input from the monitor ----------------------------------------------------

    def update(self, snapshot: Snapshot | None, api_ok: bool) -> None:
        if snapshot is not None:
            self.snapshot = snapshot
        self.api_ok = api_ok
        self.changed.set()

    def notify(self, events: list[Event]) -> None:
        if len(self._events) + len(events) > MAX_QUEUED_EVENTS:
            log.warning("MQTT not connected: dropping the oldest queued notifications")
        self._events.extend(events)
        self.changed.set()

    # ---- what the broker should hold ---------------------------------------------------

    def _boot_time(self, key: str, now: float, uptime: int | None) -> str | None:
        if not uptime:
            self._boot.pop(key, None)
            return None
        boot = now - uptime
        old = self._boot.get(key)
        if old is None or abs(old - boot) > 120:  # a real restart, not clock jitter
            self._boot[key] = boot = float(int(boot) // 60 * 60)
        return _iso(self._boot[key])

    @property
    def _availability(self) -> dict:
        return {
            "availability": [{"topic": f"{self.p}/status"}, {"topic": f"{self.p}/api"}],
            "availability_mode": "all",
        }

    def _origin(self) -> dict:
        return {"name": "Proxmox2Mqtt", "sw_version": __version__}

    def _keep(self, owner: str, present: dict[str, tuple] | list[str]) -> dict[str, tuple]:
        """The optional entities of one device: those with a value now, and those announced earlier."""
        kept = self._kept.setdefault(owner, {})
        kept.update(present if isinstance(present, dict) else dict.fromkeys(present, ()))
        return kept

    def _entity(self, out: dict, component: str, oid: str, conf: dict) -> None:
        if not self.disc:
            return
        uid = f"{self.p}_{oid}"
        # Home Assistant 2025.10 and later take the entity id from default_entity_id; older ones from object_id.
        ids = {"unique_id": uid, "object_id": uid, "default_entity_id": f"{component}.{uid.lower().replace('-', '_')}"}
        conf = {**ids, "origin": self._origin(), **self._availability, **conf}
        out[f"{self.disc}/{component}/{self.p}/{oid}/config"] = json.dumps(conf, separators=(",", ":"))

    def _monitor_device(self) -> dict:
        return {
            "identifiers": [f"{self.p}_monitor"],
            "name": "Proxmox2Mqtt",
            "manufacturer": "Proxmox2Mqtt",
            "model": "Proxmox VE monitor",
            "sw_version": __version__,
        }

    def _node_device(self, node: str) -> dict:
        return {"identifiers": [f"{self.p}_node_{slug(node)}"], "name": f"Proxmox {node}", "manufacturer": "Proxmox", "model": "Proxmox VE node"}

    # -- nodes

    # -- entity helpers

    def _num_sensor(self, out: dict, oid: str, dev: dict, name: str, field: str, unit: str | None = None, *, dclass: str | None = None,
                    icon: str | None = None, factor: float = 1, digits: int = 1, state_class: str | None = "measurement",
                    category: str | None = None) -> None:
        conf = dev | {"name": name, "value_template": _num(field, factor, digits)}
        for k, v in (("unit_of_measurement", unit), ("device_class", dclass), ("icon", icon), ("state_class", state_class), ("entity_category", category)):
            if v:
                conf[k] = v
        self._entity(out, "sensor", oid, conf)

    def _text_sensor(self, out: dict, oid: str, dev: dict, name: str, template: str, *, icon: str = "mdi:information-outline",
                     category: str | None = "diagnostic") -> None:
        conf = dev | {"name": name, "icon": icon, "value_template": template}
        if category:
            conf["entity_category"] = category
        self._entity(out, "sensor", oid, conf)

    def _ts_sensor(self, out: dict, oid: str, dev: dict, name: str, field: str, *, category: str | None = None, icon: str | None = None) -> None:
        conf = dev | {"name": name, "device_class": "timestamp", "value_template": f"{{{{ value_json.{field} }}}}"}
        if category:
            conf["entity_category"] = category
        if icon:
            conf["icon"] = icon
        self._entity(out, "sensor", oid, conf)

    def _problem(self, out: dict, oid: str, dev: dict, name: str, template: str, *, attributes: str | None = None, dclass: str = "problem") -> None:
        conf = dev | {"name": name, "device_class": dclass, "value_template": template}
        if attributes:
            conf["json_attributes_topic"] = attributes
        self._entity(out, "binary_sensor", oid, conf)

    # -- nodes

    def _node(self, n: Node, now: float, out: dict) -> None:
        sid = f"node_{slug(n.name)}"
        topic = f"{self.p}/node/{slug(n.name)}"
        not_active = sorted(s.name for s in n.services.values() if s.active != "active")
        state = {
            "name": n.name,
            "status": n.status,
            "cpu": n.cpu,
            "cpus": n.cpus,
            "cpu_model": n.cpu_model,
            "iowait": n.iowait,
            "load1": n.load1,
            "load5": n.load5,
            "load15": n.load15,
            "mem_used": n.mem_used,
            "mem_total": n.mem_total,
            "mem_percent": percent(n.mem_used, n.mem_total),
            "swap_used": n.swap_used,
            "swap_total": n.swap_total,
            "swap_percent": percent(n.swap_used, n.swap_total),
            "rootfs_used": n.rootfs_used,
            "rootfs_total": n.rootfs_total,
            "rootfs_percent": percent(n.rootfs_used, n.rootfs_total),
            "uptime": n.uptime,
            "boot_time": self._boot_time(sid, now, n.uptime),
            "boot_mode": n.boot_mode,
            "pve_version": n.pve_version,
            "kernel": n.kernel,
            "guests_running": n.guests_running,
            "guests_total": n.guests_total,
            "net_in_rate": n.net_in_rate,
            "net_out_rate": n.net_out_rate,
            "pressure_cpu": n.pressure_cpu,
            "pressure_io": n.pressure_io,
            "pressure_mem": n.pressure_mem,
            "updates": n.updates,
            "failed_tasks_24h": n.failed_tasks_24h,
            "cert_expires": _iso(n.cert_expires) if n.cert_expires else None,
            # Services that are not running. Some are idle on purpose (corosync on a single node).
            "services_not_active": not_active,
            "services_failed": sorted(s.name for s in n.services.values() if s.active == "failed"),
            "services": {s.name: s.active for s in n.services.values()},
            "interfaces": {i.name: ("up" if i.active else "down") for i in n.interfaces.values()},
        }
        out[topic] = json.dumps(state, separators=(",", ":"))
        dev = {"device": self._node_device(n.name), "state_topic": topic}
        self._problem(out, f"{sid}_online", dev, "Online", "{{ 'ON' if value_json.status == 'online' else 'OFF' }}", dclass="connectivity")
        self._num_sensor(out, f"{sid}_cpu", dev, "CPU", "cpu", "%", icon="mdi:cpu-64-bit")
        self._num_sensor(out, f"{sid}_iowait", dev, "IO wait", "iowait", "%", icon="mdi:timer-sand")
        for f, label in (("load1", "Load 1m"), ("load5", "Load 5m"), ("load15", "Load 15m")):
            self._num_sensor(out, f"{sid}_{f}", dev, label, f, icon="mdi:gauge", digits=2)
        self._num_sensor(out, f"{sid}_mem_percent", dev, "Memory", "mem_percent", "%", icon="mdi:memory")
        self._num_sensor(out, f"{sid}_swap_percent", dev, "Swap", "swap_percent", "%", icon="mdi:swap-horizontal")
        self._num_sensor(out, f"{sid}_rootfs_percent", dev, "Root disk", "rootfs_percent", "%", icon="mdi:harddisk")
        self._num_sensor(out, f"{sid}_guests_running", dev, "Guests running", "guests_running", icon="mdi:server", digits=0)
        self._num_sensor(out, f"{sid}_net_in_rate", dev, "Network in", "net_in_rate", "kB/s", dclass="data_rate", icon="mdi:download-network", factor=1000)
        self._num_sensor(out, f"{sid}_net_out_rate", dev, "Network out", "net_out_rate", "kB/s", dclass="data_rate", icon="mdi:upload-network", factor=1000)
        self._num_sensor(out, f"{sid}_updates", dev, "Updates available", "updates", icon="mdi:package-up", digits=0)
        self._num_sensor(out, f"{sid}_failed_tasks_24h", dev, "Failed tasks (24 h)", "failed_tasks_24h", icon="mdi:alert-circle-outline", digits=0)
        pressure = (("pressure_cpu", "CPU pressure"), ("pressure_io", "IO pressure"), ("pressure_mem", "Memory pressure"))
        kept = self._keep(sid, [f for f, _ in pressure if getattr(n, f) is not None])  # Proxmox VE 9 and later
        for f, label in pressure:
            if f in kept:
                self._num_sensor(out, f"{sid}_{f}", dev, label, f, "%", icon="mdi:speedometer-slow", digits=2, category="diagnostic")
        self._ts_sensor(out, f"{sid}_boot_time", dev, "Started", "boot_time")
        self._ts_sensor(out, f"{sid}_cert_expires", dev, "Certificate expires", "cert_expires", category="diagnostic", icon="mdi:certificate")
        self._problem(out, f"{sid}_services", dev, "Services problem",
                      "{{ 'ON' if value_json.services_failed else 'OFF' }}", attributes=topic)
        self._text_sensor(out, f"{sid}_services_not_active", dev, "Services not running",
                          "{{ value_json.services_not_active | join(', ') if value_json.services_not_active else 'none' }}", icon="mdi:cog-off-outline")
        for i in n.interfaces.values():
            self._problem(out, f"{sid}_if_{slug(i.name)}", dev, f"Network {i.name}",
                          f"{{{{ 'ON' if value_json.interfaces['{i.name}'] == 'up' else 'OFF' }}}}", dclass="connectivity")
        for f, label in (("pve_version", "PVE version"), ("kernel", "Kernel"), ("cpu_model", "CPU model"), ("boot_mode", "Boot mode")):
            self._text_sensor(out, f"{sid}_{f}", dev, label, f"{{{{ value_json.{f} }}}}")
        # Host sensors. A sensor without a reading this time (a rate after a restart, a glitch) keeps its
        # entity and shows "unknown".
        hw = self._keep(f"{sid}/hw", {r.key: (r.name, r.kind) for r in n.sensors})
        if hw:
            stopic = f"{self.p}/sensors/{slug(n.name)}"
            out[stopic] = json.dumps({r.key: r.value for r in n.sensors}, separators=(",", ":"))
            for key, (name, kind) in hw.items():
                conf = {
                    "device": self._node_device(n.name), "state_topic": stopic, "name": name,
                    "state_class": "total_increasing" if kind == COUNT else "measurement",
                    "value_template": f"{{{{ value_json['{key}'] if '{key}' in value_json else None }}}}",
                }
                if UNITS[kind]:
                    conf["unit_of_measurement"] = UNITS[kind]
                conf |= SENSOR_STYLE[kind]
                self._entity(out, "sensor", f"{sid}_hw_{slug(key)}", conf)

    # -- guests

    def _guest(self, g: Guest, now: float, out: dict) -> None:
        sid = f"guest_{g.vmid}"
        topic = f"{self.p}/guest/{g.vmid}"
        fullest = g.fullest_fs
        backup_age = round((now - g.last_backup) / 3600, 1) if g.last_backup else None
        state = {
            "vmid": g.vmid,
            "type": g.kind,
            "name": g.name,
            "node": g.node,
            "status": g.status,
            "cpu": g.cpu,
            "cpus": g.cpus,
            "mem_used": g.mem_used,
            "mem_total": g.mem_total,
            "mem_percent": percent(g.mem_used, g.mem_total),
            "mem_host": g.mem_host,
            "disk_used": g.disk_used,
            "disk_total": g.disk_total,
            "disk_percent": percent(g.disk_used, g.disk_total),
            "swap_percent": percent(g.swap_used, g.swap_total),
            "uptime": g.uptime,
            "boot_time": self._boot_time(sid, now, g.uptime if g.status == "running" else None),
            "net_in_rate": g.net_in_rate,
            "net_out_rate": g.net_out_rate,
            "disk_read_rate": g.disk_read_rate,
            "disk_write_rate": g.disk_write_rate,
            "lock": g.lock,
            "ha_state": g.ha_state,
            "tags": g.tags,
            "qmp_status": g.qmp_status,
            "pressure_cpu": g.pressure_cpu,
            "pressure_io": g.pressure_io,
            "pressure_mem": g.pressure_mem,
            "onboot": g.onboot,
            "passthrough": g.passthrough,
            "snapshots": g.snapshots,
            "oldest_snapshot": _iso(g.oldest_snapshot) if g.oldest_snapshot else None,
            "agent_enabled": g.agent_enabled,
            "agent_ok": g.agent_ok,
            "fs_fullest": fullest.mountpoint if fullest else None,
            "fs_fullest_percent": fullest.used_percent if fullest else None,
            "filesystems": {f.mountpoint: f.used_percent for f in g.filesystems},
            "last_backup": _iso(g.last_backup) if g.last_backup else None,
            "backup_age_hours": backup_age,
            "backup_verified": g.last_backup_verified,
            "backed_up": g.backed_up,
            "backup_problem": bool(g.backed_up is False or (g.backed_up and (backup_age is None or backup_age > self.cfg.backup_max_age_hours))
                                   or g.last_backup_verified == "failed"),
        }
        out[topic] = json.dumps(state, separators=(",", ":"))
        device = {
            "identifiers": [f"{self.p}_{sid}"],
            "name": g.label,
            "manufacturer": "Proxmox",
            "model": "Virtual machine" if g.kind == "qemu" else "LXC container",
            "via_device": f"{self.p}_node_{slug(g.node)}",
        }
        dev = {"device": device, "state_topic": topic}
        self._problem(out, f"{sid}_running", dev, "Running", "{{ 'ON' if value_json.status == 'running' else 'OFF' }}", dclass="running")
        self._text_sensor(out, f"{sid}_status", dev, "Status", "{{ value_json.status }}", icon="mdi:list-status", category=None)
        self._num_sensor(out, f"{sid}_cpu", dev, "CPU", "cpu", "%", icon="mdi:cpu-64-bit")
        self._num_sensor(out, f"{sid}_mem_percent", dev, "Memory", "mem_percent", "%", icon="mdi:memory")
        self._num_sensor(out, f"{sid}_mem_used", dev, "Memory used", "mem_used", "MiB", dclass="data_size", icon="mdi:memory", factor=MIB, digits=0)
        if g.kind == "qemu":
            self._num_sensor(out, f"{sid}_mem_host", dev, "Host memory used", "mem_host", "MiB", dclass="data_size", icon="mdi:memory", factor=MIB, digits=0)
        for f, label, icon in (("net_in_rate", "Network in", "mdi:download-network"), ("net_out_rate", "Network out", "mdi:upload-network"),
                               ("disk_read_rate", "Disk read", "mdi:harddisk"), ("disk_write_rate", "Disk write", "mdi:harddisk")):
            self._num_sensor(out, f"{sid}_{f}", dev, label, f, "kB/s", dclass="data_rate", icon=icon, factor=1000)
        present = [name for name, there in (("disk", g.kind == "lxc" or g.disk_used), ("swap", g.kind == "lxc" and g.swap_total),
                                            ("fs", g.filesystems), ("agent", g.agent_enabled), ("passthrough", g.passthrough)) if there]
        kept = self._keep(sid, present)
        if "disk" in kept:  # VMs report disk use only with the guest agent
            self._num_sensor(out, f"{sid}_disk_percent", dev, "Disk", "disk_percent", "%", icon="mdi:harddisk")
        if "swap" in kept:
            self._num_sensor(out, f"{sid}_swap_percent", dev, "Swap", "swap_percent", "%", icon="mdi:swap-horizontal")
        for f, label in (("pressure_cpu", "CPU pressure"), ("pressure_io", "IO pressure"), ("pressure_mem", "Memory pressure")):
            self._num_sensor(out, f"{sid}_{f}", dev, label, f, "%", icon="mdi:speedometer-slow", category="diagnostic")
        if "fs" in kept:
            conf = dev | {
                "name": "Fullest file system", "icon": "mdi:harddisk", "unit_of_measurement": "%", "state_class": "measurement",
                "value_template": _num("fs_fullest_percent"), "json_attributes_topic": topic,
                "json_attributes_template": "{{ {'mountpoint': value_json.fs_fullest, 'file_systems': value_json.filesystems} | tojson }}",
            }
            self._entity(out, "sensor", f"{sid}_fs_fullest", conf)
        if "agent" in kept:
            self._problem(out, f"{sid}_agent", dev, "Guest agent", "{{ 'ON' if value_json.agent_ok else 'OFF' }}", dclass="connectivity")
        self._ts_sensor(out, f"{sid}_boot_time", dev, "Started", "boot_time")
        self._ts_sensor(out, f"{sid}_last_backup", dev, "Last backup", "last_backup", icon="mdi:backup-restore")
        conf = dev | {
            "name": "Backup problem", "device_class": "problem", "value_template": "{{ 'ON' if value_json.backup_problem else 'OFF' }}",
            "json_attributes_topic": topic,
            "json_attributes_template": "{{ {'last_backup': value_json.last_backup, 'age_hours': value_json.backup_age_hours, "
                                        "'in_backup_job': value_json.backed_up, 'verified': value_json.backup_verified} | tojson }}",
        }
        self._entity(out, "binary_sensor", f"{sid}_backup_problem", conf)
        self._num_sensor(out, f"{sid}_snapshots", dev, "Snapshots", "snapshots", icon="mdi:camera-burst", digits=0, category="diagnostic")
        self._ts_sensor(out, f"{sid}_oldest_snapshot", dev, "Oldest snapshot", "oldest_snapshot", category="diagnostic", icon="mdi:camera-timer")
        self._text_sensor(out, f"{sid}_lock", dev, "Lock", "{{ value_json.lock or 'none' }}", icon="mdi:lock-outline")
        self._text_sensor(out, f"{sid}_onboot", dev, "Start at boot", "{{ 'unknown' if value_json.onboot is none else ('yes' if value_json.onboot else 'no') }}", icon="mdi:power")
        if "passthrough" in kept:
            self._text_sensor(out, f"{sid}_passthrough", dev, "Passed-through devices",
                              "{{ value_json.passthrough | join(', ') if value_json.passthrough else 'none' }}", icon="mdi:expansion-card")
        if g.kind == "qemu":
            self._text_sensor(out, f"{sid}_qmp_status", dev, "QEMU state", "{{ value_json.qmp_status or 'none' }}", icon="mdi:state-machine")

    # -- storage, pools and disks

    def _storage(self, s: Storage, out: dict) -> None:
        sid = f"storage_{slug(s.key)}"
        topic = f"{self.p}/storage/{slug(s.key)}"
        state = {
            "name": s.name, "node": s.node, "status": s.status, "type": s.plugin, "shared": s.shared,
            "content": s.content, "used": s.used, "total": s.total, "used_percent": s.used_percent,
            "free": (s.total - s.used) if s.total is not None and s.used is not None else None,
        }
        out[topic] = json.dumps(state, separators=(",", ":"))
        dev = {"device": self._node_device(s.node), "state_topic": topic}
        self._problem(out, f"{sid}_problem", dev, f"Storage {s.name} problem", "{{ 'OFF' if value_json.status == 'available' else 'ON' }}")
        self._num_sensor(out, f"{sid}_used_percent", dev, f"Storage {s.name} used", "used_percent", "%", icon="mdi:database")
        self._num_sensor(out, f"{sid}_free", dev, f"Storage {s.name} free", "free", "GiB", dclass="data_size", icon="mdi:database", factor=GIB)

    def _thinpool(self, tp: ThinPool, out: dict) -> None:
        sid = f"thin_{slug(tp.key)}"
        topic = f"{self.p}/thinpool/{slug(tp.key)}"
        out[topic] = json.dumps({"vg": tp.vg, "lv": tp.name, "node": tp.node, "size": tp.size, "used": tp.used,
                                 "used_percent": tp.used_percent, "meta_percent": tp.meta_percent}, separators=(",", ":"))
        dev = {"device": self._node_device(tp.node), "state_topic": topic}
        self._num_sensor(out, f"{sid}_used", dev, f"Thin pool {tp.vg}/{tp.name} used", "used_percent", "%", icon="mdi:database")
        self._num_sensor(out, f"{sid}_meta", dev, f"Thin pool {tp.vg}/{tp.name} metadata", "meta_percent", "%", icon="mdi:database-cog")

    def _zfs(self, z: ZfsPool, out: dict) -> None:
        sid = f"zfs_{slug(z.key)}"
        topic = f"{self.p}/zfs/{slug(z.key)}"
        out[topic] = json.dumps({"name": z.name, "node": z.node, "health": z.health, "used_percent": z.used_percent, "frag": z.frag, "errors": z.errors,
                                 "device_errors": z.device_errors, "problem": z.health.upper() != "ONLINE" or z.data_errors}, separators=(",", ":"))
        dev = {"device": self._node_device(z.node), "state_topic": topic}
        self._problem(out, f"{sid}_problem", dev, f"ZFS {z.name} problem", "{{ 'ON' if value_json.problem else 'OFF' }}", attributes=topic)
        self._num_sensor(out, f"{sid}_used", dev, f"ZFS {z.name} used", "used_percent", "%", icon="mdi:database")
        if "device_errors" in self._keep(sid, ["device_errors"] if z.device_errors is not None else []):
            self._num_sensor(out, f"{sid}_device_errors", dev, f"ZFS {z.name} device errors", "device_errors", icon="mdi:alert-circle-outline", digits=0,
                             category="diagnostic")

    def _disk(self, d: Disk, out: dict) -> None:
        sid = f"disk_{slug(d.key)}"
        topic = f"{self.p}/disk/{slug(d.key)}"
        state = {
            "node": d.node, "devpath": d.devpath, "model": d.model, "serial": d.serial, "type": d.kind,
            "size": d.size, "health": d.health, "problem": d.problem, "wearout": d.wearout, "used": d.used,
            "temperature": d.temperature, "power_on_hours": d.power_on_hours, "reallocated": d.reallocated,
            "pending": d.pending, "uncorrectable": d.uncorrectable, "media_errors": d.media_errors,
            "critical_warning": d.critical_warning, "percent_used": d.percent_used, "available_spare": d.available_spare,
            "read_rate": d.read_rate, "write_rate": d.write_rate, "busy": d.busy,
        }
        out[topic] = json.dumps(state, separators=(",", ":"))
        short = d.devpath.rsplit("/", 1)[-1]
        device = {
            "identifiers": [f"{self.p}_{sid}"],
            "name": f"Disk {short} {d.model or ''}".strip(),
            "manufacturer": (d.model or "").split(" ")[0] or None,
            "model": d.model,
            "serial_number": d.serial,
            "via_device": f"{self.p}_node_{slug(d.node)}",
        }
        device = {k: v for k, v in device.items() if v}
        dev = {"device": device, "state_topic": topic}
        self._problem(out, f"{sid}_problem", dev, "Problem", "{{ 'ON' if value_json.problem else 'OFF' }}", attributes=topic)
        self._text_sensor(out, f"{sid}_health", dev, "SMART health", "{{ value_json.health }}", icon="mdi:harddisk", category=None)
        optional = (
            ("temperature", "Temperature", "°C", {"dclass": "temperature"}),
            ("wearout", "Life left", "%", {"icon": "mdi:heart-pulse"}),
            ("power_on_hours", "Power-on time", "h", {"dclass": "duration", "category": "diagnostic", "state_class": "total_increasing"}),
            ("reallocated", "Reallocated sectors", None, {"icon": "mdi:alert-circle-outline"}),
            ("pending", "Pending sectors", None, {"icon": "mdi:alert-circle-outline"}),
            ("uncorrectable", "Uncorrectable sectors", None, {"icon": "mdi:alert-circle-outline"}),
            ("media_errors", "Media errors", None, {"icon": "mdi:alert-circle-outline"}),
            ("available_spare", "Available spare", "%", {"icon": "mdi:harddisk-plus", "category": "diagnostic"}),
            ("busy", "Busy", "%", {"icon": "mdi:gauge"}),
        )
        rates = (("read_rate", "Read", "mdi:arrow-down-bold"), ("write_rate", "Write", "mdi:arrow-up-bold"))
        kept = self._keep(sid, [f for f in [o[0] for o in optional] + [r[0] for r in rates] if getattr(d, f) is not None])
        for field, name, unit, extra in optional:
            if field in kept:
                self._num_sensor(out, f"{sid}_{field}", dev, name, field, unit, digits=0 if field != "busy" else 1, **extra)
        for field, name, icon in rates:
            if field in kept:
                self._num_sensor(out, f"{sid}_{field}", dev, name, field, "kB/s", dclass="data_rate", icon=icon, factor=1000)

    # -- Proxmox Backup Server

    def _pbs(self, pbs: Pbs, now: float, out: dict) -> None:
        sid = f"pbs_{slug(pbs.name)}"
        topic = f"{self.p}/pbs/{slug(pbs.name)}"
        state = {
            "name": pbs.name, "reachable": pbs.reachable, "error": pbs.error, "version": pbs.version, "kernel": pbs.kernel, "cpu": pbs.cpu,
            "iowait": pbs.iowait, "load1": pbs.load1, "mem_percent": percent(pbs.mem_used, pbs.mem_total),
            "swap_percent": percent(pbs.swap_used, pbs.swap_total), "root_percent": percent(pbs.root_used, pbs.root_total),
            "boot_time": self._boot_time(sid, now, pbs.uptime), "updates": pbs.updates, "failed_tasks_24h": pbs.failed_tasks_24h,
            "services": pbs.services, "services_failed": sorted(n for n, st in pbs.services.items() if st == "failed"),
            "datastores": {
                d.name: {"used_percent": d.used_percent, "free": d.avail, "total": d.total, "error": d.error, "problem": d.problem,
                         "mount_status": d.mount_status, "maintenance": d.maintenance, "full_date": _iso(d.full_date) if d.full_date else None,
                         "gc_pending": d.gc_pending, "corrupt_chunks": d.gc_still_bad}
                for d in pbs.datastores.values()
            },
            "jobs": {
                j.key: {"kind": j.kind, "id": j.id, "store": j.store, "state": j.state, "failed": j.failed,
                        "last_run": _iso(j.last_run) if j.last_run else None, "next_run": _iso(j.next_run) if j.next_run else None}
                for j in pbs.jobs.values()
            },
            "backup_groups": len(pbs.last_backup),
            "backups": {group: _iso(last) for group, last in sorted(pbs.last_backup.items())},
        }
        out[topic] = json.dumps(state, separators=(",", ":"))
        device = {"identifiers": [f"{self.p}_{sid}"], "name": f"Proxmox Backup Server {pbs.name}", "manufacturer": "Proxmox",
                  "model": "Proxmox Backup Server", **({"sw_version": pbs.version} if pbs.version else {})}
        # While the backup server does not answer, its entities are unavailable instead of showing old values.
        reachable = {"topic": topic, "value_template": "{{ 'online' if value_json.reachable else 'offline' }}"}
        dev = {"device": device, "state_topic": topic, "availability": [*self._availability["availability"], reachable]}
        # Reachability follows only the monitor's status, so it can say "unreachable".
        self._entity(out, "binary_sensor", f"{sid}_reachable", {
            "device": device, "state_topic": topic, "availability": [{"topic": f"{self.p}/status"}], "name": "Reachable", "device_class": "connectivity",
            "value_template": "{{ 'ON' if value_json.reachable else 'OFF' }}", "json_attributes_topic": topic,
            "json_attributes_template": "{{ {'error': value_json.error} | tojson }}"})
        self._num_sensor(out, f"{sid}_cpu", dev, "CPU", "cpu", "%", icon="mdi:cpu-64-bit")
        self._num_sensor(out, f"{sid}_iowait", dev, "IO wait", "iowait", "%", icon="mdi:timer-sand")
        self._num_sensor(out, f"{sid}_load1", dev, "Load 1m", "load1", icon="mdi:gauge", digits=2)
        self._num_sensor(out, f"{sid}_mem", dev, "Memory", "mem_percent", "%", icon="mdi:memory")
        self._num_sensor(out, f"{sid}_swap", dev, "Swap", "swap_percent", "%", icon="mdi:swap-horizontal")
        self._num_sensor(out, f"{sid}_root", dev, "Root disk", "root_percent", "%", icon="mdi:harddisk")
        self._num_sensor(out, f"{sid}_updates", dev, "Updates available", "updates", icon="mdi:package-up", digits=0)
        self._num_sensor(out, f"{sid}_failed_tasks", dev, "Failed tasks (24 h)", "failed_tasks_24h", icon="mdi:alert-circle-outline", digits=0)
        self._ts_sensor(out, f"{sid}_boot_time", dev, "Started", "boot_time")
        self._entity(out, "binary_sensor", f"{sid}_services", dev | {
            "name": "Services problem", "device_class": "problem", "value_template": "{{ 'ON' if value_json.services_failed else 'OFF' }}",
            "json_attributes_topic": topic, "json_attributes_template": "{{ {'failed': value_json.services_failed, 'services': value_json.services} | tojson }}"})
        self._entity(out, "sensor", f"{sid}_backup_groups", dev | {
            "name": "Backup groups", "icon": "mdi:backup-restore", "state_class": "measurement", "value_template": _num("backup_groups", digits=0),
            "json_attributes_topic": topic, "json_attributes_template": "{{ {'newest_backup': value_json.backups} | tojson }}"})
        for d in pbs.datastores.values():
            ds = f"value_json.datastores['{d.name}']"
            base = f"{sid}_ds_{slug(d.name)}"
            for field, label, unit, extra in (("used_percent", "used", "%", {}), ("free", "free", "GiB", {"device_class": "data_size"}),
                                              ("gc_pending", "waiting for garbage collection", "GiB", {"device_class": "data_size", "entity_category": "diagnostic"})):
                factor = 1 if field == "used_percent" else GIB
                expr = f"{ds}.{field}" if factor == 1 else f"({ds}.{field} / {factor})"
                conf = dev | {"name": f"Datastore {d.name} {label}", "icon": "mdi:database", "unit_of_measurement": unit, "state_class": "measurement",
                              "value_template": f"{{{{ ({expr}) | round(1) if {ds}.{field} is not none else None }}}}"} | extra
                self._entity(out, "sensor", f"{base}_{field}", conf)
            self._entity(out, "sensor", f"{base}_full_date", dev | {
                "name": f"Datastore {d.name} estimated full", "device_class": "timestamp", "icon": "mdi:calendar-alert",
                "value_template": f"{{{{ {ds}.full_date }}}}"})
            self._entity(out, "binary_sensor", f"{base}_problem", dev | {
                "name": f"Datastore {d.name} problem", "device_class": "problem",
                "value_template": f"{{{{ 'ON' if {ds}.problem or {ds}.corrupt_chunks else 'OFF' }}}}",
                "json_attributes_topic": topic, "json_attributes_template": f"{{{{ {ds} | tojson }}}}"})
        for j in pbs.jobs.values():
            jv = f"value_json.jobs['{j.key}']"
            what = JOB_LABELS[j.kind]
            label = f"{what} {j.id}" if j.kind != "gc" else f"{what} {j.store or j.id}"
            self._entity(out, "binary_sensor", f"{sid}_job_{slug(j.key)}", dev | {
                "name": f"{label} failed", "device_class": "problem", "value_template": f"{{{{ 'ON' if {jv}.failed else 'OFF' }}}}",
                "json_attributes_topic": topic, "json_attributes_template": f"{{{{ {jv} | tojson }}}}"})
            self._entity(out, "sensor", f"{sid}_job_{slug(j.key)}_last", dev | {
                "name": f"{label} last run", "device_class": "timestamp", "entity_category": "diagnostic",
                "value_template": f"{{{{ {jv}.last_run }}}}"})

    def _backups(self, snap: Snapshot, out: dict) -> None:
        """Backup coverage and cluster quorum, on the Proxmox2Mqtt device."""
        topic = f"{self.p}/backups"
        out[topic] = json.dumps({"jobs": snap.backup_jobs, "not_backed_up": snap.not_backed_up, "not_backed_up_count":
                                 len(snap.not_backed_up) if snap.not_backed_up is not None else None,
                                 "quorate": snap.quorate, "replication_failures": snap.replication_failures,
                                 "replication_failures_count": len(snap.replication_failures)}, separators=(",", ":"))
        dev = {"device": self._monitor_device(), "state_topic": topic}
        self._num_sensor(out, "backup_jobs", dev, "Backup jobs", "jobs", icon="mdi:calendar-sync", digits=0, state_class=None)
        conf = dev | {"name": "Guests without backup job", "icon": "mdi:backup-restore", "state_class": "measurement",
                      "value_template": _num("not_backed_up_count", digits=0), "json_attributes_topic": topic,
                      "json_attributes_template": "{{ {'guests': value_json.not_backed_up} | tojson }}"}
        self._entity(out, "sensor", "not_backed_up", conf)
        kept = self._keep("monitor", [name for name, there in (("replication", snap.replication_failures), ("quorate", snap.quorate is not None)) if there])
        if "replication" in kept:
            self._num_sensor(out, "replication_failures", dev, "Failing replication jobs", "replication_failures_count", digits=0)
        if "quorate" in kept:
            self._problem(out, "quorate", dev, "Cluster quorum", "{{ 'ON' if value_json.quorate else 'OFF' }}", dclass="connectivity")

    def desired(self) -> dict[str, str]:
        """Every retained message there should be right now."""
        out = {f"{self.p}/status": "online", f"{self.p}/api": "online" if self.api_ok else "offline"}
        mon = {"device": self._monitor_device()}
        if self.disc:
            # The monitor's own entities follow only the service's status, not the API.
            api = {
                "unique_id": f"{self.p}_proxmox_api", "object_id": f"{self.p}_proxmox_api",
                "default_entity_id": f"binary_sensor.{self.p.lower().replace('-', '_')}_proxmox_api", "origin": self._origin(),
                "availability_topic": f"{self.p}/status", "name": "Proxmox API", "device_class": "connectivity",
                "state_topic": f"{self.p}/api", "payload_on": "online", "payload_off": "offline",
            } | mon
            out[f"{self.disc}/binary_sensor/{self.p}/proxmox_api/config"] = json.dumps(api, separators=(",", ":"))
            ev = {
                "unique_id": f"{self.p}_events", "object_id": f"{self.p}_events",
                "default_entity_id": f"event.{self.p.lower().replace('-', '_')}_events", "origin": self._origin(),
                "availability_topic": f"{self.p}/status", "name": "Notifications", "icon": "mdi:bell-alert-outline",
                "state_topic": f"{self.p}/events", "event_types": list(EVENT_TYPES),
            } | mon
            out[f"{self.disc}/event/{self.p}/events/config"] = json.dumps(ev, separators=(",", ":"))
        snap = self.snapshot
        if snap is None:
            return out
        for n in snap.nodes.values():
            self._node(n, snap.time, out)
        for g in snap.guests.values():
            self._guest(g, snap.time, out)
        for s in snap.storages.values():
            self._storage(s, out)
        for tp in snap.thinpools.values():
            self._thinpool(tp, out)
        for z in snap.zfs.values():
            self._zfs(z, out)
        for d in snap.disks.values():
            self._disk(d, out)
        self._backups(snap, out)
        if snap.pbs is not None:
            self._pbs(snap.pbs, snap.time, out)
        # Boot times and kept entities of things that are gone.
        live = {f"node_{slug(n)}" for n in snap.nodes} | {f"guest_{g.vmid}" for g in snap.guests.values()} | {"monitor"}
        live |= {f"disk_{slug(k)}" for k in snap.disks} | {f"zfs_{slug(k)}" for k in snap.zfs}
        if snap.pbs is not None:
            live.add(f"pbs_{slug(snap.pbs.name)}")
        for key in list(self._boot):
            if key not in live:
                del self._boot[key]
        for key in list(self._kept):
            if key.split("/")[0] not in live:
                del self._kept[key]
        return out

    def _owned(self, topic: str) -> bool:
        """A retained topic this sink is responsible for (and may clear)."""
        if topic.startswith(f"{self.p}/") and topic != f"{self.p}/events":
            return True
        # <discovery prefix>/<component>/<our prefix>/<entity>/config; the discovery prefix may have several levels.
        return bool(self.disc) and topic.startswith(f"{self.disc}/") and topic.removeprefix(f"{self.disc}/").split("/")[1:2] == [self.p]

    async def sync(self, publish) -> None:
        """Send whatever differs from what the broker holds, then queued notifications."""
        want = self.desired()
        for topic in [t for t in self._sent if t not in want]:
            if self._closing:
                return
            await publish(topic, "", retain=True)
            self._sent.pop(topic, None)  # not del: the list can be emptied meanwhile (Home Assistant restarted)
        # Discovery first, so Home Assistant knows an entity before its state arrives.
        order = sorted(want, key=lambda t: not t.startswith(f"{self.disc}/") if self.disc else 0)
        for topic in order:
            payload = want[topic]
            if self._closing:
                return  # close() has said "offline": nothing may follow it
            if self._sent.get(topic) != payload:
                await publish(topic, payload, retain=True)
                self._sent[topic] = payload
        while self._events and not self._closing:
            # Taken off the queue first: a notification added meanwhile can push the oldest one out of a full queue.
            ev = self._events.popleft()
            try:
                # QoS 1: the broker confirms each notification, or the connection is rebuilt and it is sent again.
                await publish(f"{self.p}/events", json.dumps(ev.to_dict(), separators=(",", ":")), qos=1, retain=False)
            except BaseException:
                self._events.appendleft(ev)
                raise

    # ---- the connection --------------------------------------------------------------

    async def _collect_retained(self, client: aiomqtt.Client) -> None:
        """Learn what an earlier run left on the broker, so leftovers get cleared."""
        subs = [f"{self.p}/#"]
        if self.disc:
            subs.append(f"{self.disc}/+/{self.p}/+/config")
        for s in subs:
            await client.subscribe(s)

        async def gather() -> None:
            async for msg in client.messages:
                topic = str(msg.topic)
                if msg.retain and msg.payload and self._owned(topic):
                    self._sent[topic] = msg.payload.decode(errors="replace") if isinstance(msg.payload, bytes) else str(msg.payload)

        try:
            await asyncio.wait_for(gather(), COLLECT_RETAINED_SECONDS)
        except TimeoutError:
            pass
        for s in subs:
            await client.unsubscribe(s)

    async def _clear_old_name(self, client: aiomqtt.Client, marker: Path) -> None:
        """Once, after an install moved over from the old name: remove what it left on the broker.

        The old program published under servermonitor/... and announced its entities to Home Assistant under
        <discovery>/<component>/servermonitor/...; clearing those retained topics makes Home Assistant drop the
        old devices (the new ones come from this program's own topics).
        """
        old = OLD_PREFIX
        if not marker.exists() or old == self.p:  # noqa: ASYNC240 (one tiny check at connect)
            return
        subs = [f"{old}/#"] + ([f"{self.disc}/+/{old}/+/config"] if self.disc else [])
        found: set[str] = set()
        for sub in subs:
            await client.subscribe(sub)

        async def gather() -> None:
            async for msg in client.messages:
                topic = str(msg.topic)
                if msg.retain and msg.payload and (topic.startswith(old + "/") or f"/{old}/" in topic):
                    found.add(topic)

        try:
            await asyncio.wait_for(gather(), COLLECT_RETAINED_SECONDS)
        except TimeoutError:
            pass
        for sub in subs:
            await client.unsubscribe(sub)
        for topic in sorted(found):
            await client.publish(topic, "", retain=True)
        with contextlib.suppress(OSError):
            marker.unlink()  # noqa: ASYNC240
        log.info("Removed %d MQTT topics of the old name %r from the broker", len(found), old)

    async def _keep_synced(self, client: aiomqtt.Client) -> None:
        while True:
            self.changed.clear()
            await self.sync(client.publish)
            await self.changed.wait()

    async def _listen(self, client: aiomqtt.Client) -> None:
        status = f"{self.p}/status"
        await client.subscribe(status)
        if self.disc:
            await client.subscribe(f"{self.disc}/status")
        async for msg in client.messages:
            topic = str(msg.topic)
            payload = msg.payload.decode(errors="replace") if isinstance(msg.payload, bytes) else str(msg.payload)
            if topic == status:
                # The broker sends the last will of a connection that died only when it notices, which can be
                # after this connection said "online". Without this, everything would stay unavailable.
                if payload != "online" and not self._closing:
                    log.info("Status topic says %r while connected: saying online again", payload)
                    self._sent.pop(status, None)
                    self.changed.set()
            elif self.disc and topic == f"{self.disc}/status" and payload.strip().lower() == "online":
                log.info("Home Assistant restarted: announcing everything again")
                self._sent.clear()
                self.changed.set()

    async def run(self) -> None:
        cfg = self.cfg
        while True:
            try:
                async with aiomqtt.Client(
                    cfg.mqtt_host,
                    cfg.mqtt_port,
                    username=cfg.mqtt_username or None,
                    password=cfg.mqtt_password or None,
                    identifier=f"{self.p}-{os.urandom(3).hex()}",
                    tls_params=aiomqtt.TLSParameters() if cfg.mqtt_tls else None,
                    will=aiomqtt.Will(f"{self.p}/status", "offline", qos=1, retain=True),
                ) as client:
                    log.info("MQTT connected to %s:%s", cfg.mqtt_host, cfg.mqtt_port)
                    self._client = client
                    self._sent.clear()
                    await self._collect_retained(client)
                    await self._clear_old_name(client, config_path().parent / OLD_NAME_MARKER)
                    async with asyncio.TaskGroup() as tg:
                        tg.create_task(self._keep_synced(client))
                        tg.create_task(self._listen(client))
            except* aiomqtt.MqttError as group:
                log.warning("MQTT: %s; retrying in %ss", group.exceptions[0], RETRY_SECONDS)
            finally:
                self._client = None
            await asyncio.sleep(RETRY_SECONDS)

    async def close(self) -> None:
        """Say goodbye cleanly on shutdown (the will covers crashes)."""
        self._closing = True
        client = self._client
        if client is None:
            return
        try:
            await asyncio.wait_for(client.publish(f"{self.p}/status", "offline", qos=1, retain=True), 5)
        except (aiomqtt.MqttError, TimeoutError):
            pass
