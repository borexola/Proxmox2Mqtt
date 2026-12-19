"""Proxmox API answers shaped like a real single-node PVE 8/9 server."""

from __future__ import annotations

import copy

from proxmox2mqtt.proxmox import ApiError

GIB = 1024**3

RESOURCES = [
    {"id": "node/pve", "type": "node", "node": "pve", "status": "online", "cpu": 0.0523, "maxcpu": 28,
     "mem": 30 * GIB, "maxmem": 64 * GIB, "disk": 20 * GIB, "maxdisk": 94 * GIB, "uptime": 86400, "level": ""},
    {"id": "qemu/103", "type": "qemu", "vmid": 103, "name": "win", "node": "pve", "status": "running", "cpu": 0.25,
     "maxcpu": 4, "mem": 6 * GIB, "maxmem": 8 * GIB, "disk": 0, "maxdisk": 127 * GIB, "uptime": 3600,
     "netin": 1_000_000, "netout": 500_000, "diskread": 10_000_000, "diskwrite": 2_000_000, "template": 0, "tags": "win;prod"},
    {"id": "lxc/220", "type": "lxc", "vmid": 220, "name": "nginx", "node": "pve", "status": "running", "cpu": 0.01,
     "maxcpu": 2, "mem": 1 * GIB, "maxmem": 4 * GIB, "disk": 5 * GIB, "maxdisk": 20 * GIB, "uptime": 7200,
     "netin": 2000, "netout": 1000, "diskread": 0, "diskwrite": 0, "template": 0},
    {"id": "lxc/105", "type": "lxc", "vmid": 105, "name": "debian", "node": "pve", "status": "stopped", "cpu": 0,
     "maxcpu": 1, "mem": 0, "maxmem": 512 * 1024**2, "disk": 0, "maxdisk": 8 * GIB, "uptime": 0, "template": 0},
    {"id": "qemu/9000", "type": "qemu", "vmid": 9000, "name": "tmpl", "node": "pve", "status": "stopped", "template": 1},
    {"id": "storage/pve/local-lvm", "type": "storage", "storage": "local-lvm", "node": "pve", "status": "available",
     "plugintype": "lvmthin", "content": "images,rootdir", "shared": 0, "disk": 500 * GIB, "maxdisk": 1782 * GIB},
    {"id": "storage/pve/data", "type": "storage", "storage": "data", "node": "pve", "status": "available",
     "plugintype": "dir", "content": "images", "shared": 0, "disk": 399 * GIB, "maxdisk": 457 * GIB},
    {"id": "storage/pve/pbs", "type": "storage", "storage": "pbs", "node": "pve", "status": "available",
     "plugintype": "pbs", "content": "backup", "shared": 1, "disk": 2600 * GIB, "maxdisk": 4096 * GIB},
    {"id": "pool/x", "type": "pool", "pool": "x"},
]

NODE_STATUS = {
    "cpu": 0.06, "wait": 0.012, "loadavg": ["1.25", "0.90", "0.70"],
    "memory": {"used": 31 * GIB, "total": 64 * GIB, "free": 33 * GIB},
    "swap": {"used": 0, "total": 8 * GIB}, "rootfs": {"used": 21 * GIB, "total": 94 * GIB},
    "uptime": 86401, "pveversion": "pve-manager/9.1.2/abcdef", "current-kernel": {"release": "6.17.2-1-pve"},
}

DISKS = [
    {"devpath": "/dev/nvme0n1", "model": "KINGSTON SNV2S2000G", "serial": "SN0000001", "type": "nvme",
     "size": 2000 * 10**9, "health": "PASSED", "wearout": 97, "used": "LVM"},
    {"devpath": "/dev/sdb", "model": "ST4000DM000-1F2168", "serial": "SN0000002", "type": "hdd",
     "size": 4000 * 10**9, "health": "PASSED", "wearout": "N/A", "used": "partitions"},
]

NOW = 1_800_000_000  # the tests' "now"

SERVICES = [
    {"name": "pveproxy", "service": "pveproxy", "active-state": "active", "state": "running", "unit-state": "enabled"},
    {"name": "pvedaemon", "service": "pvedaemon", "active-state": "active", "state": "running", "unit-state": "enabled"},
    {"name": "corosync", "service": "corosync", "active-state": "inactive", "state": "dead", "unit-state": "enabled"},
    {"name": "chrony", "service": "chrony", "active-state": "active", "state": "running", "unit-state": "enabled"},
]
NETWORK = [
    {"iface": "enp3s0", "type": "eth", "active": 1, "exists": 1},
    {"iface": "vmbr0", "type": "bridge", "active": 1, "cidr": "192.0.2.10/24"},
    {"iface": "hostingbr0", "type": "bridge", "active": 1},
    {"iface": "tap103i0", "type": "unknown", "active": 1},
]
LVMTHIN = [{"lv": "data", "vg": "pve", "lv_size": 1782 * GIB, "used": 500 * GIB, "metadata_size": 16 * GIB, "metadata_used": 2 * GIB}]
TASKS = [
    {"upid": "UPID:pve:1:1:1:vzdump::root@pam:", "node": "pve", "type": "vzdump", "id": "", "status": "OK", "starttime": NOW - 7200, "endtime": NOW - 7000},
    {"upid": "UPID:pve:2:2:2:qmstart:103:root@pam:", "node": "pve", "type": "qmstart", "id": "103", "status": "OK", "starttime": NOW - 600, "endtime": NOW - 590},
    {"upid": "UPID:pve:3:3:3:vncproxy:103:root@pam:", "node": "pve", "type": "vncproxy", "id": "103", "starttime": NOW - 10},  # running
]
CERTS = [
    {"filename": "pve-root-ca.pem", "notafter": NOW + 3650 * 86400},
    {"filename": "pve-ssl.pem", "notafter": NOW + 700 * 86400},
]
BACKUPS = [
    {"volid": "pbs:backup/vm/103/2026-12-17T02:00:00Z", "vmid": 103, "ctime": NOW - 30 * 3600, "verification": {"state": "ok"}},
    {"volid": "pbs:backup/vm/103/2026-12-16T02:00:00Z", "vmid": 103, "ctime": NOW - 54 * 3600},
    {"volid": "pbs:backup/ct/220/2026-12-17T02:00:00Z", "vmid": 220, "ctime": NOW - 10 * 3600},
]
FSINFO = {"result": [
    {"name": "sda1", "mountpoint": "/", "type": "ext4", "total-bytes": 100 * GIB, "used-bytes": 60 * GIB},
    {"name": "sdb1", "mountpoint": "/data", "type": "xfs", "total-bytes": 200 * GIB, "used-bytes": 190 * GIB},
    {"name": "loop0", "mountpoint": "/snap/core/1", "type": "squashfs", "total-bytes": GIB, "used-bytes": GIB},
    {"name": "sr0", "mountpoint": "/media/cd", "type": "iso9660", "total-bytes": GIB, "used-bytes": GIB},
]}

PBS = {
    "/version": {"version": "4.1", "release": "2", "repoid": "x"},
    "/nodes/localhost/status": {"cpu": 0.02, "memory": {"used": GIB, "total": 4 * GIB}, "root": {"used": 2 * GIB, "total": 8 * GIB}, "uptime": 1000},
    "/status/datastore-usage": [{"store": "tank", "total": 4096 * GIB, "used": 2600 * GIB, "avail": 1496 * GIB,
                                  "estimated-full-date": NOW + 400 * 86400, "gc-status": {"pending-bytes": 5 * GIB}}],
    "/admin/gc": [{"store": "tank", "last-run-state": "OK", "last-run-endtime": NOW - 3600, "next-run": NOW + 80000}],
    "/admin/verify": [{"id": "v-weekly", "store": "tank", "last-run-state": "OK", "last-run-endtime": NOW - 86400}],
    "/admin/prune": [{"id": "default-tank", "store": "tank", "last-run-state": "OK", "last-run-endtime": NOW - 7200}],
    "/admin/sync": [],
    "/admin/datastore/tank/groups": [
        {"backup-type": "vm", "backup-id": "103", "last-backup": NOW - 20 * 3600, "backup-count": 10},
        {"backup-type": "ct", "backup-id": "220", "last-backup": NOW - 10 * 3600, "backup-count": 10},
        {"backup-type": "host", "backup-id": "desktop", "last-backup": NOW - 5 * 3600, "backup-count": 3},
    ],
    "/access/permissions": {"/datastore": {"Datastore.Audit": True}, "/system": {"Sys.Audit": True}},
}
PBS_TASKS = "/nodes/localhost/tasks?errors=true&since={since}&limit=500"

AUDITOR_PERMS = {"/": {"Sys.Audit": 1, "VM.Audit": 1, "Datastore.Audit": 1, "Pool.Audit": 1, "SDN.Audit": 1, "Mapping.Audit": 1}}


class FakeApi:
    product = "Proxmox VE"

    def __init__(self) -> None:
        self.data = {
            "/cluster/resources": copy.deepcopy(RESOURCES),
            "/nodes/pve/status": copy.deepcopy(NODE_STATUS),
            "/nodes/pve/disks/list": copy.deepcopy(DISKS),
            "/access/permissions": copy.deepcopy(AUDITOR_PERMS),
            "/nodes/pve/services": copy.deepcopy(SERVICES),
            "/nodes/pve/network": copy.deepcopy(NETWORK),
            "/nodes/pve/disks/lvmthin": copy.deepcopy(LVMTHIN),
            "/nodes/pve/disks/zfs": [],
            "/nodes/pve/replication": [],
            "/cluster/status": [{"type": "node", "name": "pve", "online": 1, "local": 1}],
            "/cluster/tasks": copy.deepcopy(TASKS),
            "/nodes/pve/certificates/info": copy.deepcopy(CERTS),
            "/cluster/backup-info/not-backed-up": [{"vmid": 105, "type": "lxc", "name": "debian"}],
            "/cluster/backup": [{"id": "backup-1", "enabled": 1, "schedule": "02:00", "storage": "pbs"}],
            "/nodes/pve/storage/pbs/content?content=backup": copy.deepcopy(BACKUPS),
            "/nodes/pve/qemu/103/status/current": {"status": "running", "qmpstatus": "running", "agent": 1, "memhost": 7 * GIB,
                                                   "pressurecpusome": 1.5, "pressureiosome": 0.2, "pressurememorysome": 0.0},
            "/nodes/pve/lxc/220/status/current": {"status": "running", "pressurecpusome": 0.1, "pressureiosome": 3.0, "pressurememorysome": 0.0},
            "/nodes/pve/qemu/103/config": {"name": "win", "onboot": 1, "hostpci0": "0000:01:00,pcie=1", "cipassword": "**********", "scsi0": "x"},
            "/nodes/pve/lxc/220/config": {"hostname": "nginx", "onboot": 1},
            "/nodes/pve/lxc/105/config": {"hostname": "debian"},
            "/nodes/pve/qemu/103/snapshot": [{"name": "before-update", "snaptime": NOW - 90 * 86400}, {"name": "current"}],
            "/nodes/pve/lxc/220/snapshot": [{"name": "current"}],
            "/nodes/pve/lxc/105/snapshot": [{"name": "current"}],
            "/nodes/pve/qemu/103/agent/get-fsinfo": copy.deepcopy(FSINFO),
        }
        self.calls: list[str] = []
        self.fail: str | None = None
        self.node_tasks: list[dict] | None = None  # /nodes/pve/tasks?errors=1...; None: answer 404
        self.status: dict[str, int] = {}  # path -> HTTP status to fail with

    async def get(self, path: str):
        self.calls.append(path)
        if self.fail:
            raise ApiError(self.fail)
        if path in self.status:
            raise ApiError(f"GET {path}: HTTP {self.status[path]}", self.status[path])
        if path.startswith("/nodes/pve/tasks?") and self.node_tasks is not None:
            return copy.deepcopy(self.node_tasks)
        if path not in self.data:
            raise ApiError(f"GET {path}: HTTP 404", 404)
        return copy.deepcopy(self.data[path])

    def set_status(self, rid: str, status: str) -> None:
        self.resource(rid)["status"] = status

    def resource(self, rid: str) -> dict:
        return next(r for r in self.data["/cluster/resources"] if r["id"] == rid)


class FakePbs(FakeApi):
    product = "PBS"

    def __init__(self, now: float = NOW) -> None:
        super().__init__()
        self.data = copy.deepcopy(PBS)
        self.tasks: list[dict] = []
        self.now = now

    async def get(self, path: str):
        if path.startswith("/nodes/localhost/tasks"):
            self.calls.append(path)
            if self.fail:
                raise ApiError(self.fail)
            return copy.deepcopy(self.tasks)
        return await super().get(path)
