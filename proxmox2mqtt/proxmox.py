"""Read-only Proxmox VE (and Proxmox Backup Server) API access, and the Proxmox VE collector.

Read-only twice over: the API tokens should only hold audit roles (PVEAuditor, PBS Audit), so the
servers refuse any change, and the client can only send GET requests: there is no code path that writes.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import re
import socket
import ssl
import time
from typing import Any
from urllib.parse import quote

import aiohttp

from . import __version__
from .config import Config
from .model import Disk, Filesystem, Guest, Interface, Node, Service, Snapshot, Storage, Task, ThinPool, ZfsPool
from .sensors import HostSensors

log = logging.getLogger("proxmox2mqtt.proxmox")

DAY = 86400
# Interfaces worth watching: physical NICs, bridges, bonds and VLANs (not tap/veth/fw devices).
WATCHED_IFACES = {"eth", "bridge", "bond", "vlan", "OVSBridge", "OVSBond", "OVSPort", "OVSIntPort"}
# File systems inside VMs that are not worth reporting.
SKIP_FS_TYPES = {"squashfs", "iso9660", "udf", "tmpfs", "devtmpfs", "overlay", "CDFS", "UDF"}
# Console sessions are tasks too, and end with an error whenever a browser tab is just closed.
IGNORED_TASKS = {"vncproxy", "vncshell", "spiceproxy", "spiceshell", "termproxy"}


class ApiError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def ca_context(ca_file: str) -> ssl.SSLContext:
    """Trust only this CA, with the normal chain and host name checks.

    Python 3.13 (Debian 13) turns on VERIFY_X509_STRICT by default, which rejects Proxmox's own CA
    (pve-root-ca.pem has no key usage extension): "CA cert does not include key usage extension".
    Only that extra strictness is turned off; the certificate must still be signed by this CA and match the host.
    """
    ctx = ssl.create_default_context(cafile=ca_file)
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    return ctx


class ApiClient:
    """GET-only JSON API client (Proxmox VE and PBS share the /api2/json shape)."""

    def __init__(self, url: str, authorization: str, *, fingerprint: bytes | None, verify_tls: bool, ca_file: str, timeout: float, product: str, role: str) -> None:
        self._base = url.rstrip("/") + "/api2/json"
        self._auth = authorization
        self._fingerprint = fingerprint
        self._verify = verify_tls
        self._ca_file = ca_file
        self._timeout = timeout
        self.product = product
        self._role = role
        self._session: aiohttp.ClientSession | None = None

    def _ssl(self) -> ssl.SSLContext | aiohttp.Fingerprint | bool:
        if self._fingerprint:
            # Pinning replaces CA checks: the certificate must be exactly this one.
            return aiohttp.Fingerprint(self._fingerprint)
        if not self._verify:
            return False
        if self._ca_file:
            return ca_context(self._ca_file)
        return True

    async def __aenter__(self) -> ApiClient:
        self._session = aiohttp.ClientSession(
            headers={"Authorization": self._auth, "User-Agent": f"proxmox2mqtt/{__version__}"},
            timeout=aiohttp.ClientTimeout(total=self._timeout),
            connector=aiohttp.TCPConnector(ssl=self._ssl(), limit=4),
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._session:
            await self._session.close()
            self._session = None

    async def get(self, path: str) -> Any:
        if self._session is None:
            raise RuntimeError("use 'async with' on the client")
        url = self._base + path
        try:
            async with self._session.get(url) as resp:
                if resp.status == 401:
                    raise ApiError(f"{self.product} GET {path}: 401, the API token was refused (check id and secret)", 401)
                if resp.status == 403:
                    raise ApiError(f"{self.product} GET {path}: 403, the token lacks a permission (give it the {self._role} role on /)", 403)
                if resp.status >= 400:
                    raise ApiError(f"{self.product} GET {path}: HTTP {resp.status} {resp.reason}", resp.status)
                body = await resp.json(content_type=None)
        except aiohttp.ClientError as exc:
            raise ApiError(f"{self.product} GET {path}: {exc.__class__.__name__}: {exc}") from exc
        except TimeoutError as exc:
            raise ApiError(f"{self.product} GET {path}: timed out") from exc
        except ValueError as exc:  # not JSON: a proxy's error page, a cut-off answer
            raise ApiError(f"{self.product} GET {path}: the answer is not JSON") from exc
        if not isinstance(body, dict) or "data" not in body:
            raise ApiError(f"{self.product} GET {path}: unexpected answer")
        return body["data"]


class ProxmoxClient(ApiClient):
    def __init__(self, cfg: Config) -> None:
        super().__init__(
            cfg.pve_url,
            f"PVEAPIToken={cfg.pve_token_id}={cfg.pve_token_secret}",
            fingerprint=cfg.fingerprint_bytes(),
            verify_tls=cfg.pve_verify_tls,
            ca_file=cfg.pve_ca_file,
            timeout=cfg.pve_timeout,
            product="Proxmox VE",
            role="PVEAuditor",
        )


def _int(v: Any) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _float(v: Any) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _leading_int(v: Any) -> int | None:
    m = re.match(r"\s*(\d+)", str(v or ""))
    return int(m.group(1)) if m else None


def _pct(fraction: Any) -> float | None:
    f = _float(fraction)
    return None if f is None else round(f * 100.0, 1)


def _bool(v: Any) -> bool | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def parse_task(r: dict, default_node: str = "") -> Task | None:
    upid = r.get("upid")
    if not upid or r.get("endtime") is None or r.get("status") is None:
        return None  # still running
    return Task(
        upid=str(upid),
        node=str(r.get("node") or default_node),
        type=str(r.get("type") or r.get("worker_type") or ""),
        id=(r.get("id") or r.get("worker_id") or None),
        status=str(r.get("status")),
        starttime=_int(r.get("starttime")),
        endtime=_int(r.get("endtime")),
        user=r.get("user"),
    )


class Collector:
    """Turns Proxmox VE API answers into Snapshots.

    Three speeds: every `poll` (status, services, tasks, pools), every `slow_poll` (guest configs,
    snapshots, guest agent file systems) and every `disk_poll` / `backup_poll` (disks and SMART,
    updates, certificates / backups). Results of the slower reads are kept between them.
    """

    COUNTERS = ("netin", "netout", "diskread", "diskwrite")

    def __init__(self, cfg: Config, api: ApiClient, sensors: HostSensors | None = None) -> None:
        self.cfg = cfg
        self.api = api
        self.sensors = sensors
        self._counters: dict[str, tuple[float, dict[str, int]]] = {}
        self._disks: dict[str, Disk] = {}
        self._disks_at = 0.0
        self._slow_at = 0.0
        self._backup_at = 0.0
        self._updates: dict[str, int] = {}
        self._certs: dict[str, int] = {}
        self._guest_slow: dict[str, dict[str, Any]] = {}  # vmid -> fields from the slow tier
        self._backups: dict[str, tuple[int, str | None]] = {}  # vmid -> (newest ctime, verification)
        self._backup_lists: dict[str, dict[str, tuple[int, str | None]]] = {}  # the same, per backup storage
        self._not_backed_up: set[str] | None = None  # vmids no backup job covers (None: not read yet)
        self._backup_jobs: int | None = None
        self._seen_tasks: set[str] = set()
        self._task_sources: set[str] = set()  # task lists read at least once: their first read is the baseline
        self._node_cache: dict[tuple[str, str], list] = {}  # (node, list) -> the last answer
        self._zfs_details: dict[str, tuple[str | None, int | None]] = {}  # pool key -> (errors line, device errors)
        self._warned: set[str] = set()

    # ---- helpers -------------------------------------------------------------------------

    async def _try(self, path: str, what: str) -> Any:
        """GET that may fail (missing feature, no permission): None, warning once per kind."""
        try:
            return await self.api.get(path)
        except ApiError as exc:
            if what not in self._warned:
                self._warned.add(what)
                log.warning("%s unavailable: %s (further failures of this kind are logged at debug level)", what, exc)
            else:
                log.debug("%s: %s", what, exc)
            return None

    # ---- the read ---------------------------------------------------------------------------

    async def read(self, now: float | None = None) -> Snapshot:
        now = time.time() if now is None else now
        resources = await self.api.get("/cluster/resources")
        snap = Snapshot(time=now)
        for r in resources if isinstance(resources, list) else []:
            if not isinstance(r, dict):
                continue
            kind = r.get("type")
            if kind == "node":
                n = self._node(r)
                snap.nodes[n.key] = n
            elif kind in ("qemu", "lxc"):
                g = self._guest(r, now)
                if g.template and not self.cfg.include_templates:
                    continue
                snap.guests[g.key] = g
            elif kind == "storage":
                s = self._storage(r)
                snap.storages[s.key] = s

        for g in snap.guests.values():
            n = snap.nodes.get(g.node)
            if n:
                n.guests_total += 1
                n.guests_running += g.status == "running"

        for n in snap.nodes.values():
            await self._read_node(n, snap)
        await self._read_cluster(snap)
        await self._read_tasks(snap, now)
        await self._read_guest_status(snap)

        if now - self._slow_at >= self.cfg.slow_poll or not self._slow_at:
            await self._read_guest_slow(snap)
            await self._read_zfs_details(snap)
            self._slow_at = now
        for key, g in snap.guests.items():
            for k, v in self._guest_slow.get(key, {}).items():
                if k == "agent_enabled" and g.agent_enabled is not None:
                    continue  # the status read of this poll is newer than the configuration read
                setattr(g, k, v)
        for key, z in snap.zfs.items():
            z.errors, z.device_errors = self._zfs_details.get(key, (None, None))

        if now - self._backup_at >= self.cfg.backup_poll or not self._backup_at:
            await self._read_backups(snap)
            self._backup_at = now
        for key, g in snap.guests.items():
            newest = self._backups.get(key)
            if newest:
                g.last_backup, g.last_backup_verified = newest
            if self._not_backed_up is not None:
                g.backed_up = key not in self._not_backed_up
        if self._not_backed_up is not None:
            # Only guests this monitor shows (so no templates unless include_templates), under their current names.
            snap.not_backed_up = sorted(g.label for key, g in snap.guests.items() if key in self._not_backed_up)
        snap.backup_jobs = self._backup_jobs

        if now - self._disks_at >= self.cfg.disk_poll or not self._disks_at:
            await self._read_disks(snap)
            self._disks_at = now
            snap.disks_read = True
        snap.disks = {k: Disk(**vars(d)) for k, d in self._disks.items()}
        self._read_host(snap)
        for n in snap.nodes.values():
            n.updates = self._updates.get(n.name)
            n.cert_expires = self._certs.get(n.name)

        # Forget counters of guests that are gone.
        for key in list(self._counters):
            if key not in snap.guests:
                del self._counters[key]
        for key in list(self._guest_slow):
            if key not in snap.guests:
                del self._guest_slow[key]
        for key in list(self._node_cache):
            if key[0] not in snap.nodes:
                del self._node_cache[key]
        _stable_order(snap)
        return snap

    async def read_live(self, snap: Snapshot, now: float | None = None) -> Snapshot:
        """A quick read between two full ones, for the web page: each node's CPU, memory and load (one request per
        node, which Proxmox works out fresh) and this host's sensors, disk activity and network. The full read
        is copied, never changed: MQTT and notifications only ever see full reads."""
        live = copy.deepcopy(snap)
        live.time = time.time() if now is None else now
        for n in live.nodes.values():
            if n.status == "online":
                status = await self._try(f"/nodes/{quote(n.name)}/status", "Node status")
                if isinstance(status, dict):
                    self._node_details(n, status)
        self._read_host(live)
        return live

    def _read_host(self, snap: Snapshot) -> None:
        """This host's own readings from /sys, when it is (or runs on) one of the nodes."""
        if self.sensors is None:
            return
        node = self._sensor_node(snap)
        if node is None:
            return
        node.sensors = self.sensors.read()
        block = self.sensors.read_block()
        for d in snap.disks.values():
            st = block.get(d.devpath.rsplit("/", 1)[-1]) if d.node == node.name else None
            if st:
                d.read_rate, d.write_rate, d.busy = st.read_rate, st.write_rate, st.busy
        # The node's network cards, counted as they happen. Only on the host itself: a container sees its own
        # network, not the host's, and then the 1-minute figure from Proxmox stays.
        # Physical cards only ("eth"): a bond's or bridge's traffic is already counted on them.
        # A bridge such as vmbr0 is visible only on the host itself, never in a container: that tells them apart.
        bridges = [i.name for i in node.interfaces.values() if i.kind in ("bridge", "OVSBridge")]
        on_host = any(self.sensors.has_net(b) for b in bridges)
        rates = self.sensors.read_net([i.name for i in node.interfaces.values() if i.kind == "eth"]) if on_host else None
        if rates is not None:
            node.net_in_rate, node.net_out_rate = rates

    # ---- per node, every poll ------------------------------------------------------------------

    async def _node_list(self, n: Node, name: str, what: str) -> list[dict]:
        """One of a node's lists. When it cannot be read (a failed request, or the node is offline) the last
        answer is used, so nothing disappears and comes back because of one missed read."""
        key = (n.name, name)
        rows = await self._try(f"/nodes/{quote(n.name)}/{name}", what) if n.status == "online" else None
        if isinstance(rows, list):
            self._node_cache[key] = [r for r in rows if isinstance(r, dict)]
        return self._node_cache.get(key, [])

    async def _read_node(self, n: Node, snap: Snapshot) -> None:
        q = quote(n.name)
        if n.status == "online":
            status = await self._try(f"/nodes/{q}/status", "Node status")
            if isinstance(status, dict):
                self._node_details(n, status)
            rrd = await self._try(f"/nodes/{q}/rrddata?timeframe=hour&cf=AVERAGE", "Node network history")
            if isinstance(rrd, list):
                self._node_rrd(n, rrd)
        for s in await self._node_list(n, "services", "Node services"):
            name = str(s.get("name") or s.get("service") or "")
            if name:
                n.services[name] = Service(name, str(s.get("active-state") or s.get("state") or "unknown"), s.get("state"), s.get("unit-state"))
        for i in await self._node_list(n, "network", "Node network interfaces"):
            if i.get("type") in WATCHED_IFACES and i.get("iface"):
                # Proxmox leaves "active" out for an interface that is down: missing means down.
                n.interfaces[str(i["iface"])] = Interface(str(i["iface"]), str(i["type"]), bool(_bool(i.get("active"))), _bool(i.get("exists")),
                                                         i.get("cidr") or i.get("address"))
        for t in await self._node_list(n, "disks/lvmthin", "LVM thin pools"):
            tp = ThinPool(n.name, str(t.get("lv")), str(t.get("vg")), _int(t.get("lv_size")), _int(t.get("used")), _int(t.get("metadata_size")), _int(t.get("metadata_used")))
            snap.thinpools[tp.key] = tp
        for z in await self._node_list(n, "disks/zfs", "ZFS pools"):
            zp = ZfsPool(n.name, str(z.get("name")), str(z.get("health") or "UNKNOWN"), _int(z.get("size")), _int(z.get("alloc")), _int(z.get("frag")))
            snap.zfs[zp.key] = zp
        for job in await self._node_list(n, "replication", "Replication status"):
            if _int(job.get("fail_count")):
                snap.replication_failures[str(job.get("id"))] = str(job.get("error") or f"{job.get('fail_count')} failed runs")

    async def _read_cluster(self, snap: Snapshot) -> None:
        status = await self._try("/cluster/status", "Cluster status")
        for entry in status if isinstance(status, list) else []:
            if isinstance(entry, dict) and entry.get("type") == "cluster":
                snap.quorate = bool(_bool(entry.get("quorate")))

    async def _read_tasks(self, snap: Snapshot, now: float) -> None:
        """Finished tasks: the cluster's list of recent ones, and each node's own list of the day's failed ones.

        The cluster list is short, so a busy hour pushes failures out of it; the node lists give the full
        count for the last 24 hours and catch a failure the cluster list no longer shows."""
        tasks: dict[str, Task] = {}
        fresh: set[str] = set()  # from lists that were read before: anything unseen in them is new
        counted: dict[str, int] = {}

        def take(source: str, rows: list, default_node: str = "") -> list[Task]:
            found = [t for t in (parse_task(r, default_node) for r in rows if isinstance(r, dict)) if t and t.type not in IGNORED_TASKS]
            for t in found:
                tasks.setdefault(t.upid, t)
            if source in self._task_sources:
                fresh.update(t.upid for t in found)
            self._task_sources.add(source)
            return found

        rows = await self._try("/cluster/tasks", "Task list")
        if isinstance(rows, list):
            recent = [t for t in take("cluster", rows) if t.failed and (t.endtime or 0) >= now - DAY]
            counted = {n.name: sum(t.node == n.name for t in recent) for n in snap.nodes.values()}
        for n in snap.nodes.values():
            if n.status != "online":
                continue
            rows = await self._try(f"/nodes/{quote(n.name)}/tasks?errors=1&since={int(now - DAY)}&limit=500", "Failed task list")
            if isinstance(rows, list):
                counted[n.name] = sum(t.failed and (t.endtime or 0) >= now - DAY for t in take(n.name, rows, n.name))
        new = [t for upid, t in tasks.items() if upid in fresh and upid not in self._seen_tasks and (t.failed or t.status.startswith("WARNINGS"))]
        snap.new_failed_tasks = sorted(new, key=lambda t: t.endtime or 0)
        # Keep every UPID ever seen, so an old task never counts as new.
        if len(self._seen_tasks) > 5000:
            self._seen_tasks = set()
        self._seen_tasks |= set(tasks)
        for n in snap.nodes.values():
            n.failed_tasks_24h = counted.get(n.name)

    async def _read_guest_status(self, snap: Snapshot) -> None:
        running = [g for g in snap.guests.values() if g.status == "running"]

        async def one(g: Guest) -> None:
            st = await self._try(f"/nodes/{quote(g.node)}/{g.kind}/{g.vmid}/status/current", "Guest status details")
            if not isinstance(st, dict):
                return
            g.pressure_cpu = _float(st.get("pressurecpusome"))
            g.pressure_io = _float(st.get("pressureiosome"))
            g.pressure_mem = _float(st.get("pressurememorysome"))
            if g.kind == "qemu":
                g.qmp_status = st.get("qmpstatus")
                g.agent_enabled = bool(_bool(st.get("agent")))  # left out of the answer when the agent is off
                g.mem_host = _int(st.get("memhost")) or g.mem_host
            else:
                g.swap_used, g.swap_total = _int(st.get("swap")), _int(st.get("maxswap"))

        await asyncio.gather(*(one(g) for g in running))

    # ---- slow tier: guest configs, snapshots, agent file systems -----------------------------------

    async def _read_guest_slow(self, snap: Snapshot) -> None:
        async def one(g: Guest) -> None:
            base = f"/nodes/{quote(g.node)}/{g.kind}/{g.vmid}"
            # Start from the last read: what cannot be read this time stays as it was.
            fields: dict[str, Any] = dict(self._guest_slow.get(g.key, {}))
            conf = await self._try(f"{base}/config", "Guest configuration")
            if isinstance(conf, dict):
                fields["onboot"] = bool(_bool(conf.get("onboot")))
                # Only names of passed-through devices; the config itself (with any secrets in it) is never kept.
                fields["passthrough"] = sorted(k for k in conf if re.fullmatch(r"(hostpci|usb|dev)\d+", k))
                if g.kind == "qemu":
                    # "1", "0" or "enabled=1,fstrim_cloned_disks=1": known here for stopped VMs too.
                    agent = str(conf.get("agent") or "0").split(",")[0].removeprefix("enabled=")
                    fields["agent_enabled"] = bool(_bool(agent))
            snaps = await self._try(f"{base}/snapshot", "Guest snapshots")
            if isinstance(snaps, list):
                real = [s for s in snaps if isinstance(s, dict) and s.get("name") != "current"]
                fields["snapshots"] = len(real)
                times = [_int(s.get("snaptime")) for s in real if _int(s.get("snaptime"))]
                fields["oldest_snapshot"] = min(times) if times else None
            agent_on = g.agent_enabled if g.agent_enabled is not None else fields.get("agent_enabled")
            if g.kind != "qemu" or agent_on is False:
                fields["agent_ok"] = None
                fields["filesystems"] = []
            elif g.status == "running" and agent_on:
                fs = await self._agent_fs(base)
                fields["agent_ok"] = fs is not None
                # A silent agent keeps the last known file systems: their notifications are not repeated when it answers again.
                fields["filesystems"] = fs if fs is not None else fields.get("filesystems", [])
            else:
                fields["agent_ok"] = None
                fields.setdefault("filesystems", [])
            self._guest_slow[g.key] = fields

        await asyncio.gather(*(one(g) for g in snap.guests.values()))

    async def _read_zfs_details(self, snap: Snapshot) -> None:
        """zpool status of every pool: data errors, and read, write and checksum errors of its devices."""
        details: dict[str, tuple[str | None, int | None]] = {}

        def device_errors(children: Any) -> int:
            total = 0
            for c in children if isinstance(children, list) else []:
                if not isinstance(c, dict):
                    continue
                if c.get("children"):
                    total += device_errors(c["children"])
                else:
                    total += sum(_int(_float(c.get(k))) or 0 for k in ("read", "write", "cksum"))
            return total

        for key, z in snap.zfs.items():
            node = snap.nodes.get(z.node)
            if node is None or node.status != "online":
                details[key] = self._zfs_details.get(key, (None, None))
                continue
            d = await self._try(f"/nodes/{quote(z.node)}/disks/zfs/{quote(z.name, safe='')}", "ZFS pool details")
            if isinstance(d, dict):
                details[key] = (str(d["errors"]) if d.get("errors") else None, device_errors(d.get("children")))
            else:
                details[key] = self._zfs_details.get(key, (None, None))
        self._zfs_details = details

    async def _agent_fs(self, base: str) -> list[Filesystem] | None:
        try:
            data = await self.api.get(f"{base}/agent/get-fsinfo")
        except ApiError as exc:
            if exc.status == 403 and "agent-403" not in self._warned:
                self._warned.add("agent-403")
                log.warning("VM file systems unavailable: the token lacks VM.GuestAgent.Audit (%s)", exc)
            return None
        result = data.get("result") if isinstance(data, dict) else None
        if not isinstance(result, list):
            return None
        out: dict[str, Filesystem] = {}
        for f in result:
            if not isinstance(f, dict):
                continue
            total, used = _int(f.get("total-bytes")), _int(f.get("used-bytes"))
            mount = str(f.get("mountpoint") or f.get("name") or "")
            if not total or used is None or not mount or f.get("type") in SKIP_FS_TYPES or mount.startswith("/snap/"):
                continue
            out.setdefault(mount, Filesystem(mount, f.get("type"), used, total))
        return sorted(out.values(), key=lambda x: x.mountpoint)

    # ---- backups ------------------------------------------------------------------------------------

    async def _read_backups(self, snap: Snapshot) -> None:
        missing = await self._try("/cluster/backup-info/not-backed-up", "Backup coverage")
        if isinstance(missing, list):
            self._not_backed_up = {str(m.get("vmid")) for m in missing if isinstance(m, dict)}
        jobs = await self._try("/cluster/backup", "Backup jobs")
        if isinstance(jobs, list):
            self._backup_jobs = sum(1 for j in jobs if isinstance(j, dict) and _bool(j.get("enabled")) is not False)
        lists: dict[str, dict[str, tuple[int, str | None]]] = {}
        known: set[str] = set()
        for s in snap.storages.values():
            if "backup" not in (s.content or "").split(","):
                continue
            ident = s.name if s.shared else s.key  # a shared storage is the same from every node
            known.add(ident)
            if ident in lists or s.status != "available":
                continue
            rows = await self._try(f"/nodes/{quote(s.node)}/storage/{quote(s.name)}/content?content=backup", "Backup list")
            if not isinstance(rows, list):
                continue
            newest: dict[str, tuple[int, str | None]] = {}
            for b in rows:
                if not isinstance(b, dict):
                    continue
                vmid, ctime = _int(b.get("vmid")), _int(b.get("ctime"))
                if vmid is None or ctime is None:
                    continue
                ver = b.get("verification") or {}
                state = ver.get("state") if isinstance(ver, dict) else None
                key = str(vmid)
                if key not in newest or ctime > newest[key][0]:
                    newest[key] = (ctime, state)
            lists[ident] = newest
        # A storage that could not be read this time keeps its last list; one that is gone is forgotten.
        self._backup_lists = {k: lists.get(k, self._backup_lists.get(k, {})) for k in known if k in lists or k in self._backup_lists}
        merged: dict[str, tuple[int, str | None]] = {}
        for newest in self._backup_lists.values():
            for key, found in newest.items():
                if key not in merged or found[0] > merged[key][0]:
                    merged[key] = found
        self._backups = merged

    # ---- disks, updates, certificates -----------------------------------------------------------------

    async def _read_disks(self, snap: Snapshot) -> None:
        disks: dict[str, Disk] = {}
        for n in snap.nodes.values():
            if n.status != "online":
                # Keep what we knew about an offline node's disks.
                disks.update({k: d for k, d in self._disks.items() if d.node == n.name})
                continue
            q = quote(n.name)
            rows = await self._try(f"/nodes/{q}/disks/list", "Disk list")
            if not isinstance(rows, list):
                disks.update({k: d for k, d in self._disks.items() if d.node == n.name})
            else:
                for raw in rows:
                    if not isinstance(raw, dict):
                        continue
                    d = self._disk(n.name, raw)
                    disks[d.key] = d
                if self.cfg.smart_details:
                    for d in [d for d in disks.values() if d.node == n.name and d.devpath]:
                        smart = await self._try(f"/nodes/{q}/disks/smart?disk={quote(d.devpath, safe='')}", "Disk SMART details")
                        if smart:
                            self._smart(d, smart)
                        elif d.key in self._disks:
                            # One failed SMART read: keep the last report instead of showing nothing.
                            old = self._disks[d.key]
                            for f in ("temperature", "power_on_hours", "reallocated", "pending", "uncorrectable", "media_errors",
                                      "critical_warning", "percent_used", "available_spare"):
                                setattr(d, f, getattr(old, f))
                            d.wearout = d.wearout if d.wearout is not None else old.wearout
            updates = await self._try(f"/nodes/{q}/apt/update", "Update list")
            if isinstance(updates, list):
                self._updates[n.name] = len(updates)
            certs = await self._try(f"/nodes/{q}/certificates/info", "Certificate info")
            if isinstance(certs, list):
                certs = [c for c in certs if isinstance(c, dict)]
                ends = [_int(c.get("notafter")) for c in certs if c.get("filename") in ("pve-ssl.pem", "pveproxy-ssl.pem")]
                ends = [e for e in ends if e]
                if ends:
                    # pveproxy-ssl.pem (a custom or ACME certificate) is the one in use when present.
                    custom = [_int(c.get("notafter")) for c in certs if c.get("filename") == "pveproxy-ssl.pem" and _int(c.get("notafter"))]
                    self._certs[n.name] = custom[0] if custom else min(ends)
        self._disks = disks

    # ---- parsing ---------------------------------------------------------------------------------

    def _sensor_node(self, snap: Snapshot) -> Node | None:
        if self.cfg.sensors_node:
            return snap.nodes.get(self.cfg.sensors_node)
        if len(snap.nodes) == 1:
            return next(iter(snap.nodes.values()))
        return snap.nodes.get(socket.gethostname().split(".")[0])

    @staticmethod
    def _node(r: dict) -> Node:
        return Node(
            name=str(r.get("node") or r.get("id", "").removeprefix("node/")),
            status=str(r.get("status") or "unknown"),
            cpu=_pct(r.get("cpu")),
            cpus=_int(r.get("maxcpu")),
            mem_used=_int(r.get("mem")),
            mem_total=_int(r.get("maxmem")),
            rootfs_used=_int(r.get("disk")),
            rootfs_total=_int(r.get("maxdisk")),
            uptime=_int(r.get("uptime")),
        )

    @staticmethod
    def _node_rrd(n: Node, rows: list) -> None:
        # The newest complete minute; the very last row can still be empty.
        for row in reversed(rows or []):
            if isinstance(row, dict) and _float(row.get("netin")) is not None:
                n.net_in_rate = round(_float(row["netin"]) or 0.0, 1)
                n.net_out_rate = round(_float(row.get("netout")) or 0.0, 1)
                # Proxmox VE 9 also records how long tasks stalled waiting for CPU, IO and memory (percent).
                for attr, field in (("pressure_cpu", "pressurecpusome"), ("pressure_io", "pressureiosome"), ("pressure_mem", "pressurememorysome")):
                    value = _float(row.get(field))
                    setattr(n, attr, None if value is None else round(value, 2))
                return

    @staticmethod
    def _smart(d: Disk, s: dict) -> None:
        if not isinstance(s, dict):
            return
        if s.get("health") and not d.health:
            d.health = s["health"]
        for a in s.get("attributes") or []:
            if not isinstance(a, dict):
                continue
            try:
                aid = int(str(a.get("id", "")).strip())
            except ValueError:
                continue
            raw = _leading_int(a.get("raw"))
            # Some drives pack more than the temperature into the raw value: anything outside 1-149 is not one.
            if aid in (194, 190) and raw is not None and 0 < raw < 150 and (d.temperature is None or aid == 194):
                d.temperature = float(raw)
            elif aid == 9:
                d.power_on_hours = raw
            elif aid == 5:
                d.reallocated = raw
            elif aid == 197:
                d.pending = raw
            elif aid == 198:
                d.uncorrectable = raw
        text = s.get("text") if isinstance(s.get("text"), str) else ""
        if text:  # NVMe (and some SAS) report as text
            fields = {
                "temperature": r"^Temperature:\s+(\d+)\s+Celsius",
                "power_on_hours": r"^Power On Hours:\s+([\d,.]+)",
                "media_errors": r"^Media and Data Integrity Errors:\s+([\d,.]+)",
                "percent_used": r"^Percentage Used:\s+(\d+)%",
                "available_spare": r"^Available Spare:\s+(\d+)%",
            }
            for name, pattern in fields.items():
                m = re.search(pattern, text, re.MULTILINE)
                if m:
                    value = int(re.sub(r"[,.]", "", m.group(1)))
                    setattr(d, name, float(value) if name == "temperature" else value)
            m = re.search(r"^Critical Warning:\s+(0x[0-9a-fA-F]+|\d+)", text, re.MULTILINE)
            if m:
                d.critical_warning = int(m.group(1), 0)
            if d.wearout is None and d.percent_used is not None:
                d.wearout = max(0, 100 - d.percent_used)

    @staticmethod
    def _node_details(n: Node, s: dict) -> None:
        load = s.get("loadavg") or []
        n.load1, n.load5, n.load15 = (_float(x) for x in (list(load) + [None] * 3)[:3])
        n.iowait = _pct(s.get("wait"))
        if s.get("cpu") is not None:
            n.cpu = _pct(s.get("cpu"))
        mem, swap, root = (s.get(k) if isinstance(s.get(k), dict) else {} for k in ("memory", "swap", "rootfs"))
        n.mem_used, n.mem_total = _int(mem.get("used")) or n.mem_used, _int(mem.get("total")) or n.mem_total
        n.swap_used, n.swap_total = _int(swap.get("used")), _int(swap.get("total"))
        n.rootfs_used = _int(root.get("used")) or n.rootfs_used
        n.rootfs_total = _int(root.get("total")) or n.rootfs_total
        n.uptime = _int(s.get("uptime")) or n.uptime
        n.pve_version = s.get("pveversion")
        kv = s.get("current-kernel") or {}
        n.kernel = kv.get("release") if isinstance(kv, dict) else None
        n.kernel = n.kernel or s.get("kversion")
        cpuinfo = s.get("cpuinfo") or {}
        n.cpu_model = cpuinfo.get("model") if isinstance(cpuinfo, dict) else None
        boot = s.get("boot-info") or {}
        if isinstance(boot, dict) and boot.get("mode"):
            n.boot_mode = str(boot["mode"]) + (" (secure boot)" if _bool(boot.get("secureboot")) else "")

    def _guest(self, r: dict, now: float) -> Guest:
        vmid = _int(r.get("vmid")) or _int(str(r.get("id", "")).rsplit("/", 1)[-1]) or 0
        tags = [t for t in str(r.get("tags") or "").replace(",", ";").split(";") if t]
        g = Guest(
            vmid=vmid,
            kind=str(r.get("type")),
            name=str(r.get("name") or ""),
            node=str(r.get("node") or ""),
            status=str(r.get("status") or "unknown"),
            cpu=_pct(r.get("cpu")),
            cpus=_int(r.get("maxcpu")),
            mem_used=_int(r.get("mem")),
            mem_total=_int(r.get("maxmem")),
            mem_host=_int(r.get("memhost")),
            disk_used=_int(r.get("disk")) or None,
            disk_total=_int(r.get("maxdisk")),
            uptime=_int(r.get("uptime")),
            lock=r.get("lock") or None,
            ha_state=r.get("hastate") or None,
            tags=tags,
            template=bool(_int(r.get("template"))),
        )
        if g.status != "running":
            g.cpu = 0.0 if g.cpu is not None else None
            g.mem_used = 0 if g.mem_used is not None else None
            g.mem_host = 0 if g.mem_host is not None else None
            g.uptime = 0
            self._counters.pop(g.key, None)
            g.net_in_rate = g.net_out_rate = g.disk_read_rate = g.disk_write_rate = 0.0
            return g
        current = {c: _int(r.get(c)) for c in self.COUNTERS}
        before = self._counters.get(g.key)
        self._counters[g.key] = (now, {c: v for c, v in current.items() if v is not None})
        if before:
            then, old = before
            elapsed = now - then
            rates = {}
            for c, v in current.items():
                prev = old.get(c)
                # A counter that went down means the guest restarted: no rate this time.
                rates[c] = round((v - prev) / elapsed, 1) if elapsed > 0 and v is not None and prev is not None and v >= prev else None
            g.net_in_rate, g.net_out_rate = rates["netin"], rates["netout"]
            g.disk_read_rate, g.disk_write_rate = rates["diskread"], rates["diskwrite"]
        return g

    @staticmethod
    def _storage(r: dict) -> Storage:
        # Proxmox lists the content types in a different order on every read: sorted, they stay put.
        return Storage(
            name=str(r.get("storage") or str(r.get("id", "")).rsplit("/", 1)[-1]),
            node=str(r.get("node") or ""),
            status=str(r.get("status") or "unknown"),
            plugin=r.get("plugintype"),
            shared=bool(_int(r.get("shared"))),
            content=",".join(sorted({c for c in str(r.get("content") or "").split(",") if c})) or None,
            used=_int(r.get("disk")),
            total=_int(r.get("maxdisk")),
        )

    @staticmethod
    def _disk(node: str, r: dict) -> Disk:
        wear = r.get("wearout")
        return Disk(
            node=node,
            devpath=str(r.get("devpath") or ""),
            model=r.get("model"),
            serial=r.get("serial"),
            kind=r.get("type"),
            size=_int(r.get("size")),
            health=r.get("health"),
            wearout=_int(wear) if str(wear).isdigit() else None,
            used=r.get("used"),
        )



def _stable_order(snap: Snapshot) -> None:
    """Proxmox returns /cluster/resources (and a storage's content list) in a different order on every read, so
    cards on the page jumped around. Everything is sorted by key here, the same order on every read."""
    snap.guests = dict(sorted(snap.guests.items(), key=lambda kv: (kv[1].vmid, kv[0])))  # 103 before 1000
    for name in ("nodes", "storages", "disks", "thinpools", "zfs"):
        setattr(snap, name, dict(sorted(getattr(snap, name).items())))
