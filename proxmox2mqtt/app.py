"""The monitor loop: read Proxmox, work out what changed, hand both to every sink."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time

from .config import Config
from .events import Detector, Event, Limits
from .model import Snapshot
from .pbs import PbsClient, PbsCollector
from .proxmox import ApiClient, ApiError, Collector, ProxmoxClient
from .sensors import HostSensors

log = logging.getLogger("proxmox2mqtt")


class UnsafeTokenError(Exception):
    pass


def write_privileges(perms: dict) -> list[str]:
    """Every privilege the token holds that is not a read-only *.Audit one, as 'path: Priv'.

    The servers answer {path: {privilege: propagate}}: every privilege listed is held. The value only
    says whether it also applies below that path, so a 0 or false there is still a held privilege."""
    out = []
    for path, privs in sorted((perms or {}).items()):
        if not isinstance(privs, dict):
            out.append(f"{path}: {privs!r}")  # not the shape we know: do not call it safe
            continue
        for priv in sorted(privs):
            if not str(priv).endswith(".Audit"):
                out.append(f"{path}: {priv}")
    return out


async def check_read_only(api: ApiClient) -> None:
    perms = await api.get("/access/permissions")
    role = "PVEAuditor" if api.product == "Proxmox VE" else "Audit"
    if not isinstance(perms, dict):
        raise ApiError(f"{api.product} GET /access/permissions: unexpected answer")
    extra = write_privileges(perms)
    if extra:
        shown = ", ".join(extra[:8]) + (f" and {len(extra) - 8} more" if len(extra) > 8 else "")
        raise UnsafeTokenError(
            f"The {api.product} API token can change things, but this monitor must be read-only. "
            f"Give the token only the {role} role (found: {shown})."
        )
    if not any(perms.values()):
        # Not unsafe, but useless: every read would come back empty. Tried again at the next read.
        raise ApiError(
            f"The {api.product} API token holds no privileges at all, so nothing can be read. "
            f"A token can never do more than its user: give the {role} role on / to the user and to the token."
        )


def merge_pbs_backups(snap: Snapshot) -> None:
    """A guest's newest backup is the newest the storages list or PBS knows of."""
    if snap.pbs is None:
        return
    for g in snap.guests.values():
        newest = snap.pbs.last_backup.get(f"{'vm' if g.kind == 'qemu' else 'ct'}/{g.vmid}")
        if newest and (g.last_backup is None or newest > g.last_backup):
            g.last_backup = newest
            g.last_backup_verified = None  # the verification known so far belongs to an older backup


def host_sensors(cfg: Config) -> HostSensors | None:
    if cfg.sensors == "off":
        return None
    sensors = HostSensors(cfg.sysfs_root)
    if cfg.sensors == "auto" and not sensors.available():
        log.info("No host sensors under %s: temperatures, fans and GPU are off", cfg.sysfs_root)
        return None
    return sensors


def build_sinks(cfg: Config) -> list:
    sinks = []
    if cfg.mqtt_host:
        from .sinks.mqtt import MqttSink

        sinks.append(MqttSink(cfg))
    if cfg.web_port:
        from .sinks.web import WebSink

        sinks.append(WebSink(cfg))
    return sinks


def _log_events(events: list[Event]) -> None:
    for ev in events:
        level = logging.INFO if ev.severity == "info" else logging.WARNING
        log.log(level, "[%s] %s", ev.severity, ev.message)


def limits(cfg: Config) -> Limits:
    return Limits(
        storage_warn_percent=cfg.storage_warn_percent,
        disk_temp_warn=cfg.disk_temp_warn,
        cpu_temp_warn=cfg.cpu_temp_warn,
        ssd_temp_warn=cfg.ssd_temp_warn,
        backup_max_age_hours=cfg.backup_max_age_hours,
        cert_warn_days=cfg.cert_warn_days,
        pressure_warn=cfg.pressure_warn,
        disk_wear_warn=cfg.disk_wear_warn,
        fan_stop_warn=cfg.fan_stop_warn,
    )


class Monitor:
    """One read of everything: Proxmox VE, and PBS when configured. Checks the tokens first."""

    def __init__(self, cfg: Config, api: ApiClient, pbs_api: ApiClient | None) -> None:
        self.cfg = cfg
        self.api = api
        self.pbs_api = pbs_api
        self.collector = Collector(cfg, api, host_sensors(cfg))
        self.pbs = PbsCollector(cfg, pbs_api) if pbs_api else None
        self.pve_checked = False
        self.pbs_checked = False

    async def read(self) -> Snapshot:
        if not self.pve_checked:
            await check_read_only(self.api)  # UnsafeTokenError stops the monitor; ApiError retries next time
            self.pve_checked = True
            log.info("Proxmox VE token checked: read-only")
        snap = await self.collector.read()
        if self.pbs is not None and self.pbs_api is not None:
            if not self.pbs_checked:
                try:
                    await check_read_only(self.pbs_api)
                    self.pbs_checked = True
                    log.info("PBS token checked: read-only")
                except ApiError as exc:
                    snap.pbs = self.pbs.unreachable(str(exc))
                    return snap
            snap.pbs = await self.pbs.read(snap.time)
            merge_pbs_backups(snap)
        return snap

    async def live(self, snap: Snapshot) -> Snapshot:
        """The quick read between full ones (Proxmox VE node status and this host's /sys; PBS is not read)."""
        return await self.collector.read_live(snap)


async def run_unconfigured(cfg: Config, problem: str) -> None:
    """The settings are incomplete (first start): serve only the web page, where they can be filled in."""
    from .sinks.web import WebSink

    log.warning("Not monitoring yet: %s. Finish the settings on the web page (Settings) or in the file.", problem)
    web = WebSink(cfg, not_configured=problem)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)
    task = asyncio.create_task(web.run(), name="sink-web")
    stopping = asyncio.create_task(stop.wait())
    await asyncio.wait({task, stopping}, return_when=asyncio.FIRST_COMPLETED)
    for t in (task, stopping):
        t.cancel()
    await asyncio.gather(task, stopping, return_exceptions=True)
    if task.done() and not task.cancelled() and task.exception():
        raise task.exception()


async def _live_reads(cfg: Config, monitor: Monitor, snap: Snapshot, sinks: list, stop: asyncio.Event, until: float) -> None:
    """Quick reads every live_poll seconds until the next full read is due. Web page only; a failure just
    leaves the page on the last values until the next full read."""
    while not stop.is_set():
        due = time.monotonic() + cfg.live_poll
        if due + cfg.live_poll / 2 > until:  # the full read comes first
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), cfg.live_poll)
        if stop.is_set():
            return
        try:
            live = await asyncio.wait_for(monitor.live(snap), max(cfg.live_poll * 2, 5.0))
        except UnsafeTokenError:
            raise
        except Exception as exc:  # noqa: BLE001 (the full read reports real problems)
            log.debug("Live read failed: %s", exc)
            return
        for s in sinks:
            s.live(live)


async def run(cfg: Config, sinks: list | None = None) -> None:
    sinks = build_sinks(cfg) if sinks is None else sinks
    if not sinks:
        log.warning("No output configured (set mqtt_host or web_port): changes are only logged")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError):  # Windows has no add_signal_handler
            loop.add_signal_handler(sig, stop.set)

    async with contextlib.AsyncExitStack() as stack:
        api = await stack.enter_async_context(ProxmoxClient(cfg))
        pbs_api = await stack.enter_async_context(PbsClient(cfg)) if cfg.pbs_url else None
        monitor = Monitor(cfg, api, pbs_api)
        detector = Detector(limits=limits(cfg))
        log.info("Reading %s every %ss%s", cfg.pve_url, cfg.poll, f" and {cfg.pbs_url}" if cfg.pbs_url else "")
        tasks = [asyncio.create_task(s.run(), name=f"sink-{s.name}") for s in sinks]
        stopping = asyncio.create_task(stop.wait(), name="stop")
        reading: asyncio.Task | None = None
        live_sinks = [s for s in sinks if hasattr(s, "live")] if cfg.live_poll and cfg.live_poll < cfg.poll else []
        try:
            while not stop.is_set():
                started = time.monotonic()
                good: Snapshot | None = None
                # A stop request does not wait for a slow read (a hanging server can take minutes).
                reading = asyncio.create_task(monitor.read(), name="read")
                await asyncio.wait({reading, stopping}, return_when=asyncio.FIRST_COMPLETED)
                if not reading.done():
                    reading.cancel()
                    await asyncio.gather(reading, return_exceptions=True)
                    break
                try:
                    snap = reading.result()
                except ApiError as exc:
                    log.warning("%s", exc)
                    events = detector.api_failed(time.time(), str(exc))
                    for s in sinks:
                        s.update(None, False)
                except UnsafeTokenError:
                    raise
                except Exception as exc:  # an answer in a shape nobody expected must not end the service
                    log.exception("Reading failed")
                    events = detector.api_failed(time.time(), f"the read failed with {exc.__class__.__name__}: {exc}")
                    for s in sinks:
                        s.update(None, False)
                else:
                    try:
                        events = detector.update(snap)
                    except Exception:  # still publish the state; the next read compares again
                        log.exception("Working out the changes failed")
                        events = []
                    for s in sinks:
                        s.update(snap, True)
                    good = snap
                if events:
                    _log_events(events)
                    for s in sinks:
                        s.notify(events)
                for t in tasks:
                    if t.done() and not t.cancelled() and t.exception():
                        raise t.exception()
                if good is not None and live_sinks:
                    await _live_reads(cfg, monitor, good, live_sinks, stop, started + cfg.poll)
                wait = max(1.0, cfg.poll - (time.monotonic() - started))
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), wait)
        finally:
            log.info("Stopping")
            for s in sinks:
                close = getattr(s, "close", None)
                if close:
                    with contextlib.suppress(Exception):
                        await close()
            pending = [*tasks, stopping] + ([reading] if reading is not None else [])
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
