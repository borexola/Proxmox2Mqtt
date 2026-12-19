"""Notifications: what changed between two snapshots that a person should hear about."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from .model import Disk, Guest, Snapshot, percent

INFO, WARNING, CRITICAL = "info", "warning", "critical"
HYSTERESIS = 2.0  # percent below a fill threshold before it counts as recovered
TEMP_HYSTERESIS = 5.0
PRESSURE_HYSTERESIS = 15.0
THROTTLE_COOLDOWN = 3600.0  # at most one throttling notification per hour
FULL_DATE_WARN_DAYS = 30
# Proxmox services whose stop breaks the server or its management.
CORE_SERVICES = {"pve-cluster", "pvedaemon", "pveproxy", "pvestatd", "pvescheduler", "corosync", "pve-firewall", "proxmox-firewall"}
# The ones that run on every Proxmox VE server: reported at start when they do not (pvescheduler runs the backup jobs).
ALWAYS_ON_SERVICES = {"pve-cluster", "pvedaemon", "pveproxy", "pvestatd", "pvescheduler"}
# systemd states a service passes through (a reload at log rotation, a restart after an update): not a state to report.
TRANSIENT_STATES = {"activating", "deactivating", "reloading", "refreshing", "maintenance"}
PBS_CORE_SERVICES = {"proxmox-backup", "proxmox-backup-proxy"}
BAD_QMP = {"io-error", "internal-error", "guest-panicked"}
JOB_NAMES = {"gc": "Garbage collection", "verify": "Verify job", "prune": "Prune job", "sync": "Sync job", "tape": "Tape backup job"}

EVENT_TYPES = (
    "monitor_started",
    "api_unreachable",
    "api_recovered",
    "node_state",
    "node_pressure",
    "service_state",
    "interface_state",
    "quorum",
    "task_failed",
    "replication_failed",
    "certificate_expiring",
    "guest_state",
    "guest_added",
    "guest_removed",
    "guest_error",
    "guest_pressure",
    "guest_fs_full",
    "guest_fs_ok",
    "storage_state",
    "storage_full",
    "storage_ok",
    "thinpool_full",
    "thinpool_ok",
    "zfs_health",
    "disk_health",
    "disk_removed",
    "disk_sectors",
    "disk_wear",
    "fan_stopped",
    "hardware_errors",
    "raid_degraded",
    "temperature_high",
    "temperature_ok",
    "cpu_throttle",
    "memory_errors",
    "backup_stale",
    "backup_ok",
    "backup_missing",
    "backup_verify_failed",
    "pbs_unreachable",
    "pbs_recovered",
    "pbs_job_failed",
    "pbs_job_ok",
    "pbs_task_failed",
    "pbs_datastore",
    "pbs_service",
)


@dataclass
class Event:
    event_type: str  # one of EVENT_TYPES
    severity: str  # info | warning | critical
    object: str  # node/pve, qemu/103, lxc/220, storage/pve/local-lvm, disk/pve/<serial>, pbs/<store>, monitor
    message: str
    time: float
    old: str | None = None
    new: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _guest_severity(old: str | None, new: str) -> str:
    if new == "running":
        return INFO
    if old == "running":
        return WARNING
    return INFO


def _disk_obj(d: Disk) -> str:
    return f"disk/{d.node}/{d.serial or d.devpath}"


def _guest_obj(g: Guest) -> str:
    return f"{g.kind}/{g.vmid}"


@dataclass
class Limits:
    storage_warn_percent: float = 90.0
    disk_temp_warn: float = 55.0
    cpu_temp_warn: float = 90.0
    ssd_temp_warn: float = 70.0
    backup_max_age_hours: float = 36.0
    cert_warn_days: float = 14.0
    pressure_warn: float = 50.0
    disk_wear_warn: float = 90.0
    fan_stop_warn: bool = True


def _pbs_service_bad(name: str, state: str | None) -> bool:
    return state == "failed" or (name in PBS_CORE_SERVICES and state == "dead")


class Detector:
    def __init__(self, storage_warn_percent: float = 90.0, disk_temp_warn: float = 55.0, cpu_temp_warn: float = 90.0, limits: Limits | None = None) -> None:
        self.lim = limits or Limits(storage_warn_percent, disk_temp_warn, cpu_temp_warn)
        self.prev: Snapshot | None = None
        self.over: set[str] = set()  # every threshold currently exceeded, by key
        self.api_down = False
        self._throttle_at: dict[str, float] = {}
        self._cert_warned: set[str] = set()
        self._full_date_warned: set[str] = set()
        self._service_state: dict[tuple[str, str], str] = {}  # (node, service) -> the last state it settled in
        self._fans_stopped: set[str] = set()

    # ---- helpers ---------------------------------------------------------------------------

    def _threshold(self, out: list[Event], key: str, value: float | None, limit: float, back: float, t: float,
                   high: str, ok: str, obj: str, high_msg: str, ok_msg: str, critical_at: float | None = None) -> None:
        if value is None:
            return
        if key not in self.over and value >= limit:
            self.over.add(key)
            sev = CRITICAL if critical_at is not None and value >= critical_at else WARNING
            out.append(Event(high, sev, obj, high_msg.format(v=f"{value:g}"), t, None, f"{value:g}"))
        elif key in self.over and value < limit - back:
            self.over.discard(key)
            out.append(Event(ok, INFO, obj, ok_msg.format(v=f"{value:g}"), t, None, f"{value:g}"))

    def _forget(self, prefix: str, live: set[str]) -> None:
        for key in [k for k in self.over if k.startswith(prefix) and k not in live]:
            self.over.discard(key)

    # ---- API reachability ------------------------------------------------------------------

    def api_failed(self, now: float, error: str) -> list[Event]:
        if self.api_down:
            return []
        self.api_down = True
        return [Event("api_unreachable", CRITICAL, "monitor", f"Proxmox API unreachable: {error}", now)]

    # ---- the comparison ------------------------------------------------------------------------

    def update(self, snap: Snapshot) -> list[Event]:
        out: list[Event] = []
        t = snap.time
        if self.api_down:
            self.api_down = False
            out.append(Event("api_recovered", INFO, "monitor", "Proxmox API reachable again", t))
        prev = self.prev
        self.prev = snap

        if prev is None:
            self._start(snap, out)
        else:
            self._changes(prev, snap, out)
        self._levels(snap, out)
        self._pbs(prev, snap, out)
        return out

    def _start(self, snap: Snapshot, out: list[Event]) -> None:
        t = snap.time
        out.append(
            Event(
                "monitor_started", INFO, "monitor",
                f"Monitoring {len(snap.nodes)} node(s), {len(snap.guests)} guest(s), {len(snap.storages)} storage(s), {len(snap.disks)} disk(s)"
                + (", PBS" if snap.pbs else ""),
                t,
            )
        )
        # At start, report only what is wrong right now.
        for n in snap.nodes.values():
            if n.status != "online":
                out.append(Event("node_state", CRITICAL, f"node/{n.name}", f"Node {n.name} is {n.status}", t, None, n.status))
            for s in n.services.values():
                if s.active in TRANSIENT_STATES:
                    continue
                self._service_state[(n.name, s.name)] = s.active
                if s.active == "failed":
                    sev = CRITICAL if s.name in CORE_SERVICES else WARNING
                    out.append(Event("service_state", sev, f"node/{n.name}", f"Service {s.name} on {n.name} has failed", t, None, s.active))
                elif s.name in ALWAYS_ON_SERVICES and s.active != "active":
                    out.append(Event("service_state", CRITICAL, f"node/{n.name}", f"Service {s.name} on {n.name} is not running ({s.active})", t, None, s.active))
        for g in snap.guests.values():
            if g.onboot and g.status != "running":
                out.append(Event("guest_state", WARNING, _guest_obj(g), f"{g.label} is {g.status} but set to start at boot", t, None, g.status))
            if g.qmp_status in BAD_QMP:
                out.append(Event("guest_error", CRITICAL, _guest_obj(g), f"{g.label} is stopped by an error: {g.qmp_status}", t, None, g.qmp_status))
            if g.last_backup_verified == "failed":
                out.append(Event("backup_verify_failed", CRITICAL, _guest_obj(g), f"The newest backup of {g.label} failed verification", t, None, "failed"))
        for s in snap.storages.values():
            if s.status != "available":
                out.append(Event("storage_state", CRITICAL, f"storage/{s.node}/{s.name}", f"Storage {s.name} on {s.node} is {s.status}", t, None, s.status))
        for d in snap.disks.values():
            if d.problem:
                out.append(self._disk_event(d, None, t))
            bad = {k: v for k, v in (("reallocated", d.reallocated), ("pending", d.pending), ("uncorrectable", d.uncorrectable), ("media errors", d.media_errors)) if v}
            if bad:
                what = ", ".join(f"{k} {v}" for k, v in bad.items())
                out.append(Event("disk_sectors", WARNING, _disk_obj(d), f"{d.model or 'Disk'} {d.devpath} on {d.node}: {what}", t, None, what))
        for z in snap.zfs.values():
            zobj = f"zfs/{z.node}/{z.name}"
            if z.health.upper() != "ONLINE":
                out.append(Event("zfs_health", CRITICAL, zobj, f"ZFS pool {z.name} on {z.node} is {z.health}", t, None, z.health))
            if z.data_errors:
                out.append(Event("zfs_health", CRITICAL, zobj, f"ZFS pool {z.name} on {z.node}: {z.errors}", t, None, z.errors))
            if z.device_errors:
                out.append(Event("zfs_health", WARNING, zobj, f"ZFS pool {z.name} on {z.node}: its devices report {z.device_errors} read, write or checksum errors",
                                 t, None, str(z.device_errors)))
        if snap.quorate is False:
            out.append(Event("quorum", CRITICAL, "cluster", "The cluster has lost quorum", t, None, "no quorum"))
        for job, err in snap.replication_failures.items():
            out.append(Event("replication_failed", WARNING, f"replication/{job}", f"Replication {job} is failing: {err}", t, None, err))
        if snap.not_backed_up:
            out.append(Event("backup_missing", WARNING, "backup", f"No backup job covers: {', '.join(snap.not_backed_up)}", t, None, str(len(snap.not_backed_up))))
        for n in snap.nodes.values():
            for r in n.sensors:
                if r.key == "mem_errors_uncorrected" and r.value:
                    out.append(Event("memory_errors", CRITICAL, f"node/{n.name}", f"{n.name}: {r.value:g} uncorrected memory errors", t, None, f"{r.value:g}"))
                elif r.key == "pci_errors_uncorrected" and r.value:
                    out.append(Event("hardware_errors", WARNING, f"node/{n.name}", f"{n.name}: {r.value:g} uncorrected PCIe errors since it started", t, None, f"{r.value:g}"))
                elif r.kind == "gauge" and r.key.startswith("raid_") and r.value:
                    out.append(Event("raid_degraded", CRITICAL, f"node/{n.name}", f"{n.name}: {r.name} {r.value:g}", t, None, f"{r.value:g}"))

    def _changes(self, prev: Snapshot, snap: Snapshot, out: list[Event]) -> None:
        t = snap.time
        for key, n in snap.nodes.items():
            old = prev.nodes.get(key)
            if not old:
                continue
            if old.status != n.status:
                sev = INFO if n.status == "online" else CRITICAL
                out.append(Event("node_state", sev, f"node/{n.name}", f"Node {n.name}: {old.status} -> {n.status}", t, old.status, n.status))
            elif n.uptime is not None and old.uptime is not None and n.uptime < old.uptime:
                out.append(Event("node_state", WARNING, f"node/{n.name}", f"Node {n.name} restarted", t, "online", "restarted"))
            for name, s in n.services.items():
                if s.active in TRANSIENT_STATES:
                    continue  # on its way somewhere: compared once it has settled
                was = self._service_state.get((n.name, name))
                self._service_state[(n.name, name)] = s.active
                if was is None or was == s.active:
                    continue
                if s.active == "active":
                    out.append(Event("service_state", INFO, f"node/{n.name}", f"Service {name} on {n.name} is running again", t, was, s.active))
                elif was == "active" or s.active == "failed":
                    sev = CRITICAL if name in CORE_SERVICES else WARNING
                    out.append(Event("service_state", sev, f"node/{n.name}", f"Service {name} on {n.name}: {was} -> {s.active}", t, was, s.active))
            for name, i in n.interfaces.items():
                was = old.interfaces.get(name)
                if was and bool(was.active) != bool(i.active):
                    if i.active:
                        out.append(Event("interface_state", INFO, f"node/{n.name}", f"Network {name} on {n.name} is up again", t, "down", "up"))
                    else:
                        out.append(Event("interface_state", CRITICAL, f"node/{n.name}", f"Network {name} on {n.name} went down", t, "up", "down"))
            self._counters(old, n, out, t)

        if prev.quorate is not None and snap.quorate is not None and prev.quorate != snap.quorate:
            if snap.quorate:
                out.append(Event("quorum", INFO, "cluster", "The cluster has quorum again", t, "no quorum", "quorate"))
            else:
                out.append(Event("quorum", CRITICAL, "cluster", "The cluster has lost quorum", t, "quorate", "no quorum"))

        for task in snap.new_failed_tasks:
            sev = WARNING if not task.failed else (CRITICAL if task.type == "vzdump" else WARNING)
            what = f"{task.type}{' ' + task.id if task.id else ''}"
            out.append(Event("task_failed", sev, f"task/{task.node}/{task.type}", f"Task {what} on {task.node}: {task.status}", t, None, task.status))

        for job, err in snap.replication_failures.items():
            if job not in prev.replication_failures:
                out.append(Event("replication_failed", WARNING, f"replication/{job}", f"Replication {job} is failing: {err}", t, None, err))

        for key, g in snap.guests.items():
            old = prev.guests.get(key)
            obj = _guest_obj(g)
            if old is None:
                out.append(Event("guest_added", INFO, obj, f"{g.label} appeared ({g.status})", t, None, g.status))
                continue
            if old.status != g.status:
                sev = _guest_severity(old.status, g.status)
                out.append(Event("guest_state", sev, obj, f"{g.label}: {old.status} -> {g.status}", t, old.status, g.status))
            elif g.status == "running" and old.uptime and g.uptime is not None and g.uptime < old.uptime:
                out.append(Event("guest_state", WARNING, obj, f"{g.label} restarted", t, "running", "restarted"))
            if old.node != g.node:
                out.append(Event("guest_state", INFO, obj, f"{g.label} moved: {old.node} -> {g.node}", t, old.node, g.node))
            if g.qmp_status != old.qmp_status and g.qmp_status in BAD_QMP:
                out.append(Event("guest_error", CRITICAL, obj, f"{g.label} is stopped by an error: {g.qmp_status}", t, old.qmp_status, g.qmp_status))
            if g.last_backup_verified == "failed" and (old.last_backup_verified != "failed" or old.last_backup != g.last_backup):
                out.append(Event("backup_verify_failed", CRITICAL, obj, f"The newest backup of {g.label} failed verification", t, old.last_backup_verified, "failed"))
        for key, g in prev.guests.items():
            if key not in snap.guests:
                out.append(Event("guest_removed", WARNING, _guest_obj(g), f"{g.label} is gone", t, g.status, None))

        if snap.not_backed_up is not None and prev.not_backed_up is not None:
            new = sorted(set(snap.not_backed_up) - set(prev.not_backed_up))
            if new:
                out.append(Event("backup_missing", WARNING, "backup", f"No backup job covers: {', '.join(new)}", t, None, str(len(snap.not_backed_up))))

        for key, s in snap.storages.items():
            old = prev.storages.get(key)
            if old and old.status != s.status:
                sev = INFO if s.status == "available" else CRITICAL
                out.append(Event("storage_state", sev, f"storage/{s.node}/{s.name}", f"Storage {s.name} on {s.node}: {old.status} -> {s.status}", t, old.status, s.status))

        for key, z in snap.zfs.items():
            old = prev.zfs.get(key)
            if not old:
                continue
            zobj = f"zfs/{z.node}/{z.name}"
            if old.health != z.health:
                sev = INFO if z.health.upper() == "ONLINE" else CRITICAL
                out.append(Event("zfs_health", sev, zobj, f"ZFS pool {z.name} on {z.node}: {old.health} -> {z.health}", t, old.health, z.health))
            if z.data_errors and z.errors != old.errors:
                out.append(Event("zfs_health", CRITICAL, zobj, f"ZFS pool {z.name} on {z.node}: {z.errors}", t, old.errors, z.errors))
            if z.device_errors is not None and old.device_errors is not None and z.device_errors > old.device_errors:
                out.append(Event("zfs_health", WARNING, zobj, f"ZFS pool {z.name} on {z.node}: its devices report {z.device_errors} read, write or checksum errors "
                                 f"(was {old.device_errors})", t, str(old.device_errors), str(z.device_errors)))

        if snap.disks_read:
            for key, d in snap.disks.items():
                old = prev.disks.get(key)
                if (old.health if old else None) != d.health and (d.problem or (old and old.problem)):
                    out.append(self._disk_event(d, old.health if old else None, t))
                elif old and not old.critical_warning and d.critical_warning:
                    out.append(self._disk_event(d, old.health, t))
                if old:
                    for label, attr in (("reallocated", "reallocated"), ("pending", "pending"), ("uncorrectable", "uncorrectable"), ("media errors", "media_errors")):
                        a, b = getattr(old, attr), getattr(d, attr)
                        if a is not None and b is not None and b > a:
                            sev = CRITICAL if attr in ("pending", "uncorrectable", "media_errors") else WARNING
                            out.append(Event("disk_sectors", sev, _disk_obj(d), f"{d.model or 'Disk'} {d.devpath} on {d.node}: {label} {a} -> {b}", t, str(a), str(b)))
            for key, d in prev.disks.items():
                if key not in snap.disks:
                    out.append(Event("disk_removed", WARNING, _disk_obj(d), f"Disk {d.model or ''} {d.devpath} on {d.node} is no longer seen".replace("  ", " "), t, d.health, None))

    def _counters(self, old, n, out: list[Event], t: float) -> None:
        """Host sensors that are counters or switches: throttling, memory and PCIe errors, fans, software RAID."""
        before = {r.key: r.value for r in old.sensors}
        obj = f"node/{n.name}"
        for r in n.sensors:
            prev = before.get(r.key)
            if prev is None:
                continue
            if r.kind == "fan":
                key = f"fan/{n.name}/{r.key}"
                if prev > 0 and r.value <= 0 and self.lim.fan_stop_warn and t - self._throttle_at.get(key, -THROTTLE_COOLDOWN) >= THROTTLE_COOLDOWN:
                    self._throttle_at[key] = t
                    self._fans_stopped.add(key)
                    out.append(Event("fan_stopped", WARNING, obj, f"{r.name} on {n.name} has stopped (it was at {prev:g} rpm)", t, f"{prev:g}", "0"))
                elif r.value > 0 and key in self._fans_stopped:
                    self._fans_stopped.discard(key)
                    out.append(Event("fan_stopped", INFO, obj, f"{r.name} on {n.name} is turning again ({r.value:g} rpm)", t, "0", f"{r.value:g}"))
            elif r.kind == "gauge" and r.key.startswith("raid_"):
                if r.value > prev:
                    out.append(Event("raid_degraded", CRITICAL, obj, f"{n.name}: {r.name} {prev:g} -> {r.value:g}", t, f"{prev:g}", f"{r.value:g}"))
                elif r.value < prev and r.value == 0:
                    out.append(Event("raid_degraded", INFO, obj, f"{n.name}: {r.name.removesuffix(' missing disks')} is complete again", t, f"{prev:g}", "0"))
            elif r.value <= prev:
                continue
            elif r.key == "cpu_throttle_package":
                key = f"throttle/{n.name}"
                if t - self._throttle_at.get(key, -THROTTLE_COOLDOWN) >= THROTTLE_COOLDOWN:
                    self._throttle_at[key] = t
                    out.append(Event("cpu_throttle", WARNING, obj, f"The CPU of {n.name} is throttling because of heat ({r.value - prev:g} new events)", t, f"{prev:g}", f"{r.value:g}"))
            elif r.key == "mem_errors_corrected":
                out.append(Event("memory_errors", WARNING, obj, f"{n.name}: {r.value - prev:g} new corrected memory errors (ECC)", t, f"{prev:g}", f"{r.value:g}"))
            elif r.key == "mem_errors_uncorrected":
                out.append(Event("memory_errors", CRITICAL, obj, f"{n.name}: {r.value - prev:g} new uncorrected memory errors", t, f"{prev:g}", f"{r.value:g}"))
            elif r.key == "pci_errors_uncorrected":
                out.append(Event("hardware_errors", CRITICAL, obj, f"{n.name}: {r.value - prev:g} new uncorrected PCIe errors (the monitor's log names the device)",
                                 t, f"{prev:g}", f"{r.value:g}"))

    # ---- levels with hysteresis (checked on every read, including the first) -----------------------

    def _levels(self, snap: Snapshot, out: list[Event]) -> None:
        t, lim = snap.time, self.lim
        live: set[str] = set()

        def th(key: str, *args, **kw) -> None:
            live.add(key)
            self._threshold(out, key, *args, **kw)

        for key, s in snap.storages.items():
            th(f"storage/{key}", s.used_percent, lim.storage_warn_percent, HYSTERESIS, t, "storage_full", "storage_ok", f"storage/{s.node}/{s.name}",
               f"Storage {s.name} on {s.node} is {{v}}% full", f"Storage {s.name} on {s.node} is back to {{v}}% full", critical_at=98)
        for key, tp in snap.thinpools.items():
            obj = f"thinpool/{tp.node}/{tp.vg}/{tp.name}"
            th(f"thin/{key}", tp.used_percent, lim.storage_warn_percent, HYSTERESIS, t, "thinpool_full", "thinpool_ok", obj,
               f"Thin pool {tp.vg}/{tp.name} on {tp.node} is {{v}}% full", f"Thin pool {tp.vg}/{tp.name} on {tp.node} is back to {{v}}% full", critical_at=98)
            th(f"thinmeta/{key}", tp.meta_percent, min(80.0, lim.storage_warn_percent), HYSTERESIS, t, "thinpool_full", "thinpool_ok", obj,
               f"Thin pool {tp.vg}/{tp.name} on {tp.node}: metadata {{v}}% full", f"Thin pool {tp.vg}/{tp.name} on {tp.node}: metadata back to {{v}}%", critical_at=95)
        for key, z in snap.zfs.items():
            th(f"zfs/{key}", z.used_percent, min(80.0, lim.storage_warn_percent), HYSTERESIS, t, "storage_full", "storage_ok", f"zfs/{z.node}/{z.name}",
               f"ZFS pool {z.name} on {z.node} is {{v}}% full", f"ZFS pool {z.name} on {z.node} is back to {{v}}% full", critical_at=95)
        for key, g in snap.guests.items():
            if g.kind == "lxc":  # a container's root disk is known without an agent
                th(f"fs/{key}/rootfs", percent(g.disk_used, g.disk_total), lim.storage_warn_percent, HYSTERESIS, t, "guest_fs_full", "guest_fs_ok", _guest_obj(g),
                   f"{g.label}: its root disk is {{v}}% full", f"{g.label}: its root disk is back to {{v}}% full", critical_at=98)
            for fs in g.filesystems:
                th(f"fs/{key}/{fs.mountpoint}", fs.used_percent, lim.storage_warn_percent, HYSTERESIS, t, "guest_fs_full", "guest_fs_ok", _guest_obj(g),
                   f"{g.label}: {fs.mountpoint} is {{v}}% full", f"{g.label}: {fs.mountpoint} is back to {{v}}% full", critical_at=98)
            if g.status == "running":
                for what, value in (("CPU", g.pressure_cpu), ("IO", g.pressure_io), ("memory", g.pressure_mem)):
                    th(f"pressure/{key}/{what}", value, lim.pressure_warn, PRESSURE_HYSTERESIS, t, "guest_pressure", "guest_pressure", _guest_obj(g),
                       f"{g.label} is waiting on {what} {{v}}% of the time", f"{g.label}: {what} pressure back to {{v}}%")
            if g.backed_up and g.last_backup:
                age_h = round((t - g.last_backup) / 3600, 1)
                th(f"backup/{key}", age_h, lim.backup_max_age_hours, 0.0, t, "backup_stale", "backup_ok", _guest_obj(g),
                   f"The newest backup of {g.label} is {{v}} hours old", f"{g.label} has a new backup")
        for key, d in snap.disks.items():
            hot = lim.ssd_temp_warn if (d.kind or "").lower() in ("ssd", "nvme") else lim.disk_temp_warn
            th(f"temp/disk/{key}", d.temperature, hot, TEMP_HYSTERESIS, t, "temperature_high", "temperature_ok", _disk_obj(d),
               f"{d.model or 'Disk'} {d.devpath} on {d.node} is at {{v}} °C", f"{d.model or 'Disk'} {d.devpath} on {d.node} cooled down to {{v}} °C",
               critical_at=hot + 10)
            # wearout is the life left; a worn-out SSD does not recover, so this is said once.
            th(f"wear/{key}", None if d.wearout is None else 100 - d.wearout, lim.disk_wear_warn, 0.0, t, "disk_wear", "disk_wear", _disk_obj(d),
               f"{d.model or 'Disk'} {d.devpath} on {d.node} has used {{v}}% of its rated life", f"{d.model or 'Disk'} {d.devpath} on {d.node}: {{v}}% of its rated life used",
               critical_at=100)
        for n in snap.nodes.values():
            # A storage on the same file system (usually "local") already reports the root disk filling up.
            if not any(s.node == n.name and s.total == n.rootfs_total for s in snap.storages.values()):
                th(f"rootfs/{n.name}", percent(n.rootfs_used, n.rootfs_total), lim.storage_warn_percent, HYSTERESIS, t, "storage_full", "storage_ok", f"node/{n.name}",
                   f"The root disk of {n.name} is {{v}}% full", f"The root disk of {n.name} is back to {{v}}% full", critical_at=98)
            # Waiting on CPU is normal on a busy host; waiting on IO or memory half the time is not.
            for what, value in (("IO", n.pressure_io), ("memory", n.pressure_mem)):
                th(f"pressure/node/{n.name}/{what}", value, lim.pressure_warn, PRESSURE_HYSTERESIS, t, "node_pressure", "node_pressure", f"node/{n.name}",
                   f"{n.name} is waiting on {what} {{v}}% of the time", f"{n.name}: {what} pressure back to {{v}}%")
            for r in n.sensors:
                if r.key == "cpu_package":
                    th(f"temp/cpu/{n.name}", r.value, lim.cpu_temp_warn, TEMP_HYSTERESIS, t, "temperature_high", "temperature_ok", f"node/{n.name}",
                       f"CPU of {n.name} is at {{v}} °C", f"CPU of {n.name} cooled down to {{v}} °C", critical_at=lim.cpu_temp_warn + 10)
                elif r.kind == "temperature" and r.key.startswith(("nvme_", "drive_")):
                    label = r.name.removesuffix(" temperature")
                    hot = lim.ssd_temp_warn if r.key.startswith("nvme_") else lim.disk_temp_warn  # drive_: SATA, HDD or SSD
                    th(f"temp/sensor/{n.name}/{r.key}", r.value, hot, TEMP_HYSTERESIS, t, "temperature_high", "temperature_ok", f"node/{n.name}",
                       f"{label} is at {{v}} °C", f"{label} cooled down to {{v}} °C", critical_at=hot + 10)
                elif r.kind == "temperature" and r.limit is not None:
                    # Board, RAM, chipset and other sensors: against the chip's own critical limit, 10 °C early.
                    label = r.name.removesuffix(" temperature")
                    th(f"temp/sensor/{n.name}/{r.key}", r.value, r.limit - 10, TEMP_HYSTERESIS, t, "temperature_high", "temperature_ok", f"node/{n.name}",
                       f"{label} of {n.name} is at {{v}} °C (its limit is {r.limit:g} °C)", f"{label} of {n.name} cooled down to {{v}} °C", critical_at=r.limit)
            if n.cert_expires:
                # Said when it comes within cert_warn_days, again 3 days before, and again once expired.
                days = (n.cert_expires - t) / 86400
                stage = "expired" if days < 0 else "soon" if days < 3 else "warn" if days < lim.cert_warn_days else None
                key = f"cert/{n.name}/{n.cert_expires}/{stage}"
                if stage and key not in self._cert_warned:
                    self._cert_warned.add(key)
                    sev = WARNING if stage == "warn" else CRITICAL
                    when = "has expired" if days < 0 else f"expires in {days:.0f} days"
                    out.append(Event("certificate_expiring", sev, f"node/{n.name}", f"The certificate of {n.name} {when}", t, None, f"{days:.0f}"))
        # Forget hysteresis state of things that are gone (a disk not read this time keeps its value).
        for prefix in ("storage/", "thin/", "thinmeta/", "zfs/", "fs/", "pressure/", "backup/", "temp/", "wear/", "rootfs/"):
            self._forget(prefix, live)

    # ---- Proxmox Backup Server -------------------------------------------------------------------------

    def _pbs(self, prev: Snapshot | None, snap: Snapshot, out: list[Event]) -> None:
        pbs, t = snap.pbs, snap.time
        if pbs is None:
            return
        before = prev.pbs if prev else None
        obj = f"pbs/{pbs.name}"
        if not pbs.reachable:
            if before is None or before.reachable:
                out.append(Event("pbs_unreachable", CRITICAL, obj, f"Backup server {pbs.name} unreachable: {pbs.error}", t))
            return
        if before is not None and not before.reachable:
            out.append(Event("pbs_recovered", INFO, obj, f"Backup server {pbs.name} reachable again", t))
        # While the server was unreachable `before` kept its datastores, jobs and services as last seen,
        # so nothing is reported a second time when it comes back.
        for key, job in pbs.jobs.items():
            was = before.jobs.get(key) if before else None
            name = f"{JOB_NAMES[job.kind]} {job.id}" + (f" ({job.store})" if job.store and job.store != job.id else "")
            if job.failed and (was is None or not was.failed or was.last_run != job.last_run):
                out.append(Event("pbs_job_failed", WARNING if job.kind == "prune" else CRITICAL, obj, f"{name} failed: {job.state}", t, was.state if was else None, job.state))
            elif was is not None and was.failed and not job.failed and job.state:
                out.append(Event("pbs_job_ok", INFO, obj, f"{name} succeeded again", t, was.state, job.state))
        for task in pbs.new_failed_tasks:
            what = f"{task.type}{' ' + task.id if task.id else ''}"
            sev = CRITICAL if task.type in ("backup", "verify", "verificationjob", "garbage_collection") and task.failed else WARNING
            out.append(Event("pbs_task_failed", sev, obj, f"Backup server task {what}: {task.status}", t, None, task.status))
        for name, state in pbs.services.items():
            was = before.services.get(name) if before else None
            bad, was_bad = _pbs_service_bad(name, state), _pbs_service_bad(name, was)
            if bad and not was_bad:
                sev = CRITICAL if name in PBS_CORE_SERVICES else WARNING
                out.append(Event("pbs_service", sev, obj, f"Service {name} on backup server {pbs.name} is {state}", t, was, state))
            elif was_bad and state == "running":
                out.append(Event("pbs_service", INFO, obj, f"Service {name} on backup server {pbs.name} is running again", t, was, state))
        self._threshold(out, f"pbsroot/{pbs.name}", percent(pbs.root_used, pbs.root_total), self.lim.storage_warn_percent, HYSTERESIS, t, "storage_full", "storage_ok", obj,
                        f"The root disk of backup server {pbs.name} is {{v}}% full", f"The root disk of backup server {pbs.name} is back to {{v}}% full", critical_at=98)
        for name, ds in pbs.datastores.items():
            dobj = f"pbs/{pbs.name}/{name}"
            old = before.datastores.get(name) if before else None
            if ds.problem and (old is None or old.problem != ds.problem):
                # An error is a fault; unmounting a removable datastore or maintenance mode is somebody's choice.
                out.append(Event("pbs_datastore", CRITICAL if ds.error else WARNING, dobj, f"Datastore {name} on {pbs.name}: {ds.problem}", t, old.problem if old else None, ds.problem))
            elif old is not None and old.problem and not ds.problem:
                out.append(Event("pbs_datastore", INFO, dobj, f"Datastore {name} on {pbs.name} is fine again", t, old.problem, None))
            if ds.gc_still_bad and ds.gc_still_bad > ((old.gc_still_bad if old else None) or 0):
                out.append(Event("pbs_datastore", CRITICAL, dobj, f"Datastore {name} on {pbs.name} holds {ds.gc_still_bad} corrupt chunks: backups using them cannot be restored",
                                 t, str(old.gc_still_bad) if old and old.gc_still_bad is not None else None, str(ds.gc_still_bad)))
            self._threshold(out, f"pbsds/{name}", ds.used_percent, self.lim.storage_warn_percent, HYSTERESIS, t, "storage_full", "storage_ok", dobj,
                            f"Datastore {name} on {pbs.name} is {{v}}% full", f"Datastore {name} on {pbs.name} is back to {{v}}% full", critical_at=98)
            if ds.full_date:
                days = (ds.full_date - t) / 86400
                if days < FULL_DATE_WARN_DAYS and name not in self._full_date_warned:
                    self._full_date_warned.add(name)
                    out.append(Event("pbs_datastore", WARNING, dobj, f"Datastore {name} on {pbs.name} will be full in about {max(days, 0):.0f} days", t, None, f"{days:.0f}"))
                elif days >= FULL_DATE_WARN_DAYS + 7:
                    self._full_date_warned.discard(name)
            else:
                self._full_date_warned.discard(name)

    @staticmethod
    def _disk_event(d: Disk, old_health: str | None, t: float) -> Event:
        sev = CRITICAL if d.problem else INFO
        what = f"{d.model or 'Disk'} {d.devpath} on {d.node}"
        detail = f"SMART health {d.health}" + (f", critical warning 0x{d.critical_warning:02x}" if d.critical_warning else "")
        return Event("disk_health", sev, _disk_obj(d), f"{what}: {detail}", t, old_health, d.health)
