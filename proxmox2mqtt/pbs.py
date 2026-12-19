"""Proxmox Backup Server: host status, services, updates, datastores, jobs (garbage collection, verify,
prune, sync, tape), failed tasks and the newest backup of every guest. Read-only, with a token that
holds only audit roles."""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import quote

from .config import Config
from .model import Pbs, PbsDatastore, PbsJob, Task
from .proxmox import DAY, IGNORED_TASKS, ApiClient, ApiError, _float, _int, parse_task

log = logging.getLogger("proxmox2mqtt.pbs")


class PbsClient(ApiClient):
    def __init__(self, cfg: Config) -> None:
        super().__init__(
            cfg.pbs_url,
            # PBS separates token id and secret with ':' (Proxmox VE uses '=').
            f"PBSAPIToken={cfg.pbs_token_id}:{cfg.pbs_token_secret}",
            fingerprint=cfg.pbs_fingerprint_bytes(),
            verify_tls=cfg.pbs_verify_tls,
            ca_file=cfg.pbs_ca_file,
            timeout=cfg.pve_timeout,
            product="PBS",
            role="Audit",
        )


class PbsCollector:
    # Sync jobs pulling from a remote need the RemoteAudit role as well, tape jobs TapeAudit: without
    # them the server answers with an empty list.
    JOBS = {"gc": "/admin/gc", "verify": "/admin/verify", "prune": "/admin/prune", "sync": "/admin/sync", "tape": "/tape/backup"}
    JOB_KINDS = tuple(JOBS)

    def __init__(self, cfg: Config, api: ApiClient) -> None:
        self.cfg = cfg
        self.api = api
        self._seen_tasks: set[str] | None = None
        self._groups_at = 0.0
        self._groups: dict[str, dict[str, int]] = {}  # datastore -> {"vm/103": newest backup}
        self._updates: int | None = None
        self._sync_all = True  # ask for push jobs too; servers older than 3.3 refuse the parameter
        self._last: Pbs | None = None  # the last read that reached the server
        self._warned: set[str] = set()

    async def _try(self, path: str, what: str) -> Any:
        try:
            return await self.api.get(path)
        except ApiError as exc:
            if what not in self._warned:
                self._warned.add(what)
                log.warning("PBS %s unavailable: %s", what, exc)
            return None

    def _newest(self) -> dict[str, int]:
        newest: dict[str, int] = {}
        for groups in self._groups.values():
            for key, last in groups.items():
                if last > newest.get(key, 0):
                    newest[key] = last
        return newest

    def unreachable(self, error: str) -> Pbs:
        """What to report while the server does not answer: its datastores and jobs as last seen, so they
        do not vanish (and their notifications are not repeated) because of a restart or one missed read."""
        pbs = Pbs(name=self.cfg.pbs_name, reachable=False, error=error, last_backup=self._newest())
        if self._last is not None:
            pbs.version, pbs.datastores, pbs.jobs, pbs.services = self._last.version, self._last.datastores, self._last.jobs, self._last.services
        return pbs

    async def _sync_jobs(self) -> Any:
        if self._sync_all:
            try:
                return await self.api.get("/admin/sync?sync-direction=all")
            except ApiError as exc:
                if exc.status != 400:
                    if "sync jobs" not in self._warned:
                        self._warned.add("sync jobs")
                        log.warning("PBS sync jobs unavailable: %s", exc)
                    return None
                self._sync_all = False
        return await self._try("/admin/sync", "sync jobs")

    async def read(self, now: float | None = None) -> Pbs:
        now = time.time() if now is None else now
        try:
            version = await self.api.get("/version")
        except ApiError as exc:
            return self.unreachable(str(exc))
        pbs = Pbs(name=self.cfg.pbs_name, reachable=True)
        pbs.version = f"{version.get('version', '')}.{version.get('release', '')}".strip(".") if isinstance(version, dict) else None

        status = await self._try("/nodes/localhost/status", "host status")
        if isinstance(status, dict):
            cpu, wait = _float(status.get("cpu")), _float(status.get("wait"))
            pbs.cpu = None if cpu is None else round(cpu * 100, 1)
            pbs.iowait = None if wait is None else round(wait * 100, 1)
            mem, root, swap = (status.get(k) if isinstance(status.get(k), dict) else {} for k in ("memory", "root", "swap"))
            pbs.mem_used, pbs.mem_total = _int(mem.get("used")), _int(mem.get("total"))
            pbs.root_used, pbs.root_total = _int(root.get("used")), _int(root.get("total"))
            pbs.swap_used, pbs.swap_total = _int(swap.get("used")), _int(swap.get("total"))
            load = status.get("loadavg")
            pbs.load1 = _float(load[0]) if isinstance(load, list) and load else None
            kernel = status.get("current-kernel")
            pbs.kernel = (kernel.get("release") if isinstance(kernel, dict) else None) or status.get("kversion")
            pbs.uptime = _int(status.get("uptime"))

        services = await self._try("/nodes/localhost/services", "services")
        if isinstance(services, list):
            pbs.services = {str(s.get("name") or s.get("service")): str(s.get("state") or "unknown") for s in services if isinstance(s, dict)}
        elif self._last is not None:
            pbs.services = self._last.services

        usage = await self._try("/status/datastore-usage", "datastore usage")
        for d in usage if isinstance(usage, list) else []:
            if not isinstance(d, dict):
                continue
            gc = d.get("gc-status") if isinstance(d.get("gc-status"), dict) else {}
            total, used, avail = _int(d.get("total")), _int(d.get("used")), _int(d.get("avail"))
            full = _int(d.get("estimated-full-date"))
            ds = PbsDatastore(
                name=str(d.get("store")),
                total=total if total and total > 0 else None,
                used=used if used is not None and used >= 0 else None,
                avail=avail if avail is not None and avail >= 0 else None,
                # 0 or a time already past is how the server says "never": the use is flat or going down.
                full_date=full if full and full > now else None,
                error=d.get("error") or None,
                mount_status=d.get("mount-status"),
                gc_pending=_int(gc.get("pending-bytes")),
                gc_still_bad=_int(gc.get("still-bad")),
            )
            pbs.datastores[ds.name] = ds
        if usage is None and self._last is not None:
            pbs.datastores = self._last.datastores
        stores = await self._try("/admin/datastore", "datastore list")
        for d in stores if isinstance(stores, list) else []:
            ds = pbs.datastores.get(str(d.get("store"))) if isinstance(d, dict) else None
            if ds is not None:
                # "offline", "read-only" or "type=read-only,message=..."
                ds.maintenance = str(d["maintenance"]).split(",")[0].removeprefix("type=") if d.get("maintenance") else None

        for kind, path in self.JOBS.items():
            rows = await self._sync_jobs() if kind == "sync" else await self._try(path, f"{kind} jobs")
            if not isinstance(rows, list):
                # Not read this time: the jobs of this kind stay as they were.
                if self._last is not None:
                    pbs.jobs |= {k: j for k, j in self._last.jobs.items() if j.kind == kind}
                continue
            for j in rows:
                ident = str(j.get("id") or j.get("store") or "") if isinstance(j, dict) else ""
                if not ident:
                    continue
                job = PbsJob(kind, ident, j.get("store"), j.get("last-run-state") or None, _int(j.get("last-run-endtime")), _int(j.get("next-run")))
                pbs.jobs[job.key] = job

        rows = await self._try(f"/nodes/localhost/tasks?errors=true&since={int(now - DAY)}&limit=500", "task list")
        if isinstance(rows, list):
            tasks: list[Task] = [t for t in (parse_task(r, "pbs") for r in rows if isinstance(r, dict)) if t and t.type not in IGNORED_TASKS]
            failed = [t for t in tasks if t.failed]
            pbs.failed_tasks_24h = len(failed)
            seen = {t.upid for t in tasks}
            if self._seen_tasks is not None:
                pbs.new_failed_tasks = [t for t in tasks if t.upid not in self._seen_tasks]
            self._seen_tasks = (self._seen_tasks or set()) | seen
            if len(self._seen_tasks) > 5000:
                self._seen_tasks = seen

        if now - self._groups_at >= self.cfg.backup_poll or not self._groups_at:
            await self._read_groups(pbs)
            updates = await self._try("/nodes/localhost/apt/update", "update list")
            if isinstance(updates, list):
                self._updates = len(updates)
            self._groups_at = now
        pbs.updates = self._updates
        pbs.last_backup = self._newest()
        self._last = pbs
        return pbs

    async def _read_groups(self, pbs: Pbs) -> None:
        """The newest backup of every group, in every namespace of every datastore."""
        groups: dict[str, dict[str, int]] = {}
        for store, ds in pbs.datastores.items():
            if ds.error or ds.mount_status == "notmounted":
                continue
            listed = await self._try(f"/admin/datastore/{quote(store)}/namespace", "namespaces")
            namespaces = {""} | {str(n.get("ns") or "") for n in listed or [] if isinstance(n, dict)}
            newest: dict[str, int] = {}
            complete = True
            for ns in sorted(namespaces):
                rows = await self._try(f"/admin/datastore/{quote(store)}/groups" + (f"?ns={quote(ns, safe='')}" if ns else ""), "backup groups")
                if not isinstance(rows, list):
                    complete = False
                    continue
                for g in rows:
                    if not isinstance(g, dict):
                        continue
                    key = f"{g.get('backup-type')}/{g.get('backup-id')}"
                    last = _int(g.get("last-backup"))
                    if last and last > newest.get(key, 0):
                        newest[key] = last
            if complete:
                groups[store] = newest
        # A datastore that could not be read this time keeps its last list; one that is gone is forgotten.
        self._groups = {s: groups.get(s, self._groups.get(s, {})) for s in pbs.datastores if s in groups or s in self._groups}
