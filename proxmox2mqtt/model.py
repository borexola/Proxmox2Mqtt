"""What one read of the Proxmox server looks like. Plain data, no I/O."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from .sensors import Reading

GOOD_DISK_HEALTH = {"PASSED", "OK"}


def percent(used: int | float | None, total: int | float | None) -> float | None:
    if used is None or not total:
        return None
    return round(100.0 * used / total, 1)


@dataclass
class Service:
    name: str  # pveproxy, pvedaemon, corosync ...
    active: str  # systemd ActiveState: active | inactive | failed | activating ...
    sub: str | None = None  # systemd SubState: running | dead | exited ...
    enabled: str | None = None  # systemd UnitFileState


@dataclass
class Interface:
    name: str
    kind: str  # eth | bridge | bond | vlan | OVSBridge ...
    active: bool | None
    exists: bool | None = None
    address: str | None = None


@dataclass
class ThinPool:
    node: str
    name: str  # lv
    vg: str
    size: int | None
    used: int | None
    meta_size: int | None
    meta_used: int | None

    @property
    def key(self) -> str:
        return f"{self.node}_{self.vg}_{self.name}"

    @property
    def used_percent(self) -> float | None:
        return percent(self.used, self.size)

    @property
    def meta_percent(self) -> float | None:
        return percent(self.meta_used, self.meta_size)


@dataclass
class ZfsPool:
    node: str
    name: str
    health: str
    size: int | None = None
    alloc: int | None = None
    frag: int | None = None
    errors: str | None = None  # zpool status "errors:" line; None when not read
    device_errors: int | None = None  # read, write and checksum errors of all its devices together

    @property
    def data_errors(self) -> bool:
        return bool(self.errors) and not self.errors.lower().startswith("no known data errors")

    @property
    def key(self) -> str:
        return f"{self.node}_{self.name}"

    @property
    def used_percent(self) -> float | None:
        return percent(self.alloc, self.size)


@dataclass
class Node:
    name: str
    status: str  # online | offline | unknown
    cpu: float | None = None  # percent of all cores
    cpus: int | None = None
    cpu_model: str | None = None
    iowait: float | None = None  # percent
    load1: float | None = None
    load5: float | None = None
    load15: float | None = None
    mem_used: int | None = None
    mem_total: int | None = None
    swap_used: int | None = None
    swap_total: int | None = None
    rootfs_used: int | None = None
    rootfs_total: int | None = None
    uptime: int | None = None  # seconds
    pve_version: str | None = None
    kernel: str | None = None
    boot_mode: str | None = None  # efi | legacy-bios (+ secure boot)
    guests_running: int = 0
    guests_total: int = 0
    net_in_rate: float | None = None  # bytes per second, last minute's average
    net_out_rate: float | None = None
    # Pressure stall, percent of the last minute (Proxmox VE 9 and later)
    pressure_cpu: float | None = None
    pressure_io: float | None = None
    pressure_mem: float | None = None
    updates: int | None = None  # packages with an update available
    cert_expires: int | None = None  # earliest notAfter of the node's certificates (epoch)
    services: dict[str, Service] = field(default_factory=dict)
    interfaces: dict[str, Interface] = field(default_factory=dict)
    failed_tasks_24h: int | None = None
    sensors: list[Reading] = field(default_factory=list)  # host sensors, when the monitor can read them

    @property
    def key(self) -> str:
        return self.name


@dataclass
class Filesystem:
    mountpoint: str
    type: str | None
    used: int
    total: int

    @property
    def used_percent(self) -> float | None:
        return percent(self.used, self.total)


@dataclass
class Guest:
    vmid: int
    kind: str  # qemu | lxc
    name: str
    node: str
    status: str  # running | stopped | paused | suspended | unknown ...
    cpu: float | None = None  # percent of the guest's cores
    cpus: int | None = None
    mem_used: int | None = None
    mem_total: int | None = None
    mem_host: int | None = None  # VMs: memory the host really spends on it
    disk_used: int | None = None  # only meaningful for containers (or VMs with the guest agent)
    disk_total: int | None = None
    swap_used: int | None = None  # containers
    swap_total: int | None = None
    uptime: int | None = None
    net_in_rate: float | None = None  # bytes per second
    net_out_rate: float | None = None
    disk_read_rate: float | None = None
    disk_write_rate: float | None = None
    lock: str | None = None  # backup, migrate, snapshot ...
    ha_state: str | None = None
    tags: list[str] = field(default_factory=list)
    template: bool = False
    # From status/current (running guests): pressure stall, percent of the last 10 s
    pressure_cpu: float | None = None
    pressure_io: float | None = None
    pressure_mem: float | None = None
    qmp_status: str | None = None  # VMs: running | paused | io-error | internal-error ...
    agent_enabled: bool | None = None
    # From the config and the guest agent (slow tier)
    onboot: bool | None = None
    passthrough: list[str] = field(default_factory=list)  # hostpci / usb / dev entries
    snapshots: int | None = None
    oldest_snapshot: int | None = None  # epoch
    agent_ok: bool | None = None  # the agent answered
    filesystems: list[Filesystem] = field(default_factory=list)
    # Backups
    last_backup: int | None = None  # epoch of the newest backup found
    last_backup_verified: str | None = None  # ok | failed | None (not verified)
    backed_up: bool | None = None  # covered by a backup job

    @property
    def key(self) -> str:
        return str(self.vmid)

    @property
    def label(self) -> str:
        return f"{'VM' if self.kind == 'qemu' else 'CT'} {self.vmid} {self.name}".strip()

    @property
    def fullest_fs(self) -> Filesystem | None:
        fs = [f for f in self.filesystems if f.total]
        return max(fs, key=lambda f: f.used / f.total) if fs else None


@dataclass
class Storage:
    name: str
    node: str
    status: str  # available | unknown | ...
    plugin: str | None = None
    shared: bool = False
    content: str | None = None
    used: int | None = None
    total: int | None = None

    @property
    def key(self) -> str:
        return f"{self.node}_{self.name}"

    @property
    def used_percent(self) -> float | None:
        return percent(self.used, self.total)


@dataclass
class Disk:
    node: str
    devpath: str
    model: str | None = None
    serial: str | None = None
    kind: str | None = None  # hdd | ssd | nvme | usb ...
    size: int | None = None
    health: str | None = None  # PASSED | OK | FAILED | UNKNOWN ...
    wearout: int | None = None  # percent of life left, SSDs only
    used: str | None = None  # LVM, ZFS, partitions, mounted ...
    # From the SMART report, when read
    temperature: float | None = None  # °C
    power_on_hours: int | None = None
    reallocated: int | None = None  # ATA: reallocated sectors
    pending: int | None = None  # ATA: sectors waiting to be reallocated
    uncorrectable: int | None = None  # ATA: offline uncorrectable sectors
    media_errors: int | None = None  # NVMe: media and data integrity errors
    critical_warning: int | None = None  # NVMe: non-zero means the drive reports a problem
    percent_used: int | None = None  # NVMe: endurance used
    available_spare: int | None = None  # NVMe: percent
    # From /sys/block (host sensors)
    read_rate: float | None = None  # bytes per second
    write_rate: float | None = None
    busy: float | None = None  # percent of time with I/O in flight

    @property
    def key(self) -> str:
        ident = self.serial or self.devpath.rsplit("/", 1)[-1]
        return f"{self.node}_{ident}"

    @property
    def problem(self) -> bool | None:
        if self.critical_warning:
            return True
        if not self.health or self.health.upper() == "UNKNOWN":
            return None
        return self.health.upper() not in GOOD_DISK_HEALTH


@dataclass
class Task:
    upid: str
    node: str
    type: str  # vzdump, qmstart, garbage_collection, verificationjob ...
    id: str | None
    status: str  # OK | WARNINGS: n | error text
    starttime: int | None
    endtime: int | None
    user: str | None = None

    @property
    def failed(self) -> bool:
        return self.status != "OK" and not self.status.startswith("WARNINGS")


@dataclass
class PbsJob:
    kind: str  # gc | verify | prune | sync | tape
    id: str
    store: str | None
    state: str | None  # OK | error text | None (never ran)
    last_run: int | None
    next_run: int | None

    @property
    def key(self) -> str:
        return f"{self.kind}_{self.id}"

    @property
    def failed(self) -> bool:
        return bool(self.state) and self.state != "OK" and not self.state.startswith("WARNINGS")


@dataclass
class PbsDatastore:
    name: str
    total: int | None
    used: int | None
    avail: int | None
    full_date: int | None  # estimated epoch when full
    error: str | None = None
    mount_status: str | None = None  # mounted | notmounted | nonremovable
    gc_pending: int | None = None  # bytes waiting for garbage collection
    gc_still_bad: int | None = None  # chunks that failed verification and are still there after garbage collection
    maintenance: str | None = None  # read-only, offline ...: backups to it fail meanwhile

    @property
    def problem(self) -> str | None:
        """Why backups to this datastore would fail right now, if they would."""
        if self.error:
            return self.error
        if self.mount_status == "notmounted":
            return "not mounted"
        if self.maintenance:
            return f"maintenance mode: {self.maintenance}"
        return None

    @property
    def used_percent(self) -> float | None:
        return percent(self.used, self.total)


@dataclass
class Pbs:
    name: str  # host label for Home Assistant
    reachable: bool
    error: str | None = None
    version: str | None = None
    cpu: float | None = None
    mem_used: int | None = None
    mem_total: int | None = None
    root_used: int | None = None
    root_total: int | None = None
    swap_used: int | None = None
    swap_total: int | None = None
    load1: float | None = None
    iowait: float | None = None  # percent
    kernel: str | None = None
    uptime: int | None = None
    updates: int | None = None  # packages with an update available
    services: dict[str, str] = field(default_factory=dict)  # name -> systemd SubState (running, dead, failed ...)
    datastores: dict[str, PbsDatastore] = field(default_factory=dict)
    jobs: dict[str, PbsJob] = field(default_factory=dict)
    failed_tasks_24h: int | None = None
    new_failed_tasks: list[Task] = field(default_factory=list)
    last_backup: dict[str, int] = field(default_factory=dict)  # "vm/103", "ct/220", "host/x" -> epoch


@dataclass
class Snapshot:
    time: float
    nodes: dict[str, Node] = field(default_factory=dict)
    guests: dict[str, Guest] = field(default_factory=dict)
    storages: dict[str, Storage] = field(default_factory=dict)
    disks: dict[str, Disk] = field(default_factory=dict)
    disks_read: bool = False  # False: this read did not include disks (kept from an earlier one)
    thinpools: dict[str, ThinPool] = field(default_factory=dict)
    zfs: dict[str, ZfsPool] = field(default_factory=dict)
    quorate: bool | None = None  # None: not a cluster
    new_failed_tasks: list[Task] = field(default_factory=list)  # failed since the last read
    not_backed_up: list[str] | None = None  # guest labels no backup job covers (None: not read)
    backup_jobs: int | None = None
    replication_failures: dict[str, str] = field(default_factory=dict)  # job id -> error
    pbs: Pbs | None = None

    def to_dict(self) -> dict:
        return {
            "time": self.time,
            "nodes": [asdict(n) for n in self.nodes.values()],
            "guests": [asdict(g) for g in self.guests.values()],
            "storages": [asdict(s) | {"used_percent": s.used_percent} for s in self.storages.values()],
            "disks": [asdict(d) | {"problem": d.problem} for d in self.disks.values()],
            "thinpools": [asdict(t) | {"used_percent": t.used_percent, "meta_percent": t.meta_percent} for t in self.thinpools.values()],
            "zfs": [asdict(z) | {"used_percent": z.used_percent} for z in self.zfs.values()],
            "quorate": self.quorate,
            "not_backed_up": self.not_backed_up,
            "backup_jobs": self.backup_jobs,
            "replication_failures": self.replication_failures,
            "pbs": asdict(self.pbs) if self.pbs else None,
        }
