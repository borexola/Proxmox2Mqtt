"""Command line: `proxmox2mqtt run` (the service) and `proxmox2mqtt check` (one read, printed)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import sys

from . import __version__
from .app import Monitor, UnsafeTokenError, run, run_unconfigured
from .config import ConfigError, load
from .model import percent
from .pbs import PbsClient
from .proxmox import ApiError, ProxmoxClient


def _gib(n: int | None) -> str:
    return "-" if n is None else f"{n / 1024**3:.1f} GiB"


def _when(ts: int | None) -> str:
    if not ts:
        return "-"
    import datetime as dt

    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


async def _check(cfg, as_json: bool) -> int:
    async with contextlib.AsyncExitStack() as stack:
        api = await stack.enter_async_context(ProxmoxClient(cfg))
        pbs_api = await stack.enter_async_context(PbsClient(cfg)) if cfg.pbs_url else None
        monitor = Monitor(cfg, api, pbs_api)
        await monitor.read()  # the first read primes rates (network, GPU, power, disk I/O)
        await asyncio.sleep(2)
        snap = await monitor.read()
    if as_json:
        print(json.dumps(snap.to_dict(), indent=2))
        return 0
    if not snap.nodes:
        print("The Proxmox VE token sees no node: it lacks Sys.Audit. Give the PVEAuditor role on / to the user and to the token "
              "(a token can never do more than its user).", file=sys.stderr)
        return 1
    print("Tokens are read-only (only *.Audit privileges).\n")
    for n in snap.nodes.values():
        print(f"Node {n.name}: {n.status}, CPU {n.cpu}%, memory {percent(n.mem_used, n.mem_total)}%, load {n.load1}, {n.pve_version or ''}")
        print(f"  {n.cpu_model or ''} | kernel {n.kernel} | boot {n.boot_mode}")
        print(f"  network in {n.net_in_rate} B/s, out {n.net_out_rate} B/s | updates {n.updates} | failed tasks 24 h {n.failed_tasks_24h} | certificate until {_when(n.cert_expires)}")
        if n.pressure_io is not None:
            print(f"  pressure: CPU {n.pressure_cpu}%, IO {n.pressure_io}%, memory {n.pressure_mem}%")
        bad = [f"{s.name}={s.active}" for s in n.services.values() if s.active != "active"]
        print(f"  services: {len(n.services)} ({', '.join(bad) or 'all active'})")
        print("  network: " + ", ".join(f"{i.name}({i.kind}) {'up' if i.active else 'down'}" for i in n.interfaces.values()))
        for r in n.sensors:
            print(f"  {r.name:<48} {r.value:g} {r.unit or ''}")
    if snap.quorate is not None:
        print(f"Cluster quorate: {snap.quorate}")
    print()
    for g in sorted(snap.guests.values(), key=lambda g: g.vmid):
        fs = g.fullest_fs
        extra = f" fullest fs {fs.mountpoint} {fs.used_percent}%" if fs else ""
        print(f"  {g.label:<28} {g.status:<8} CPU {g.cpu}% mem {percent(g.mem_used, g.mem_total)}% onboot {g.onboot} "
              f"backup {_when(g.last_backup)}{' (no job)' if g.backed_up is False else ''} snapshots {g.snapshots}{extra}"
              + (f" passthrough {','.join(g.passthrough)}" if g.passthrough else ""))
    print()
    for s in snap.storages.values():
        print(f"  storage {s.name:<20} {s.status:<10} {s.used_percent}% of {_gib(s.total)} ({s.node})")
    for t in snap.thinpools.values():
        print(f"  thin pool {t.vg}/{t.name:<14} data {t.used_percent}%  metadata {t.meta_percent}%")
    for z in snap.zfs.values():
        print(f"  zfs {z.name:<20} {z.health} {z.used_percent}% | {z.errors or 'errors not read'} | device errors {z.device_errors}")
    print(f"  backup jobs: {snap.backup_jobs}, guests without a job: {', '.join(snap.not_backed_up or []) or 'none'}")
    print()
    for d in snap.disks.values():
        extra = [f"{d.temperature:g} °C" if d.temperature is not None else ""]
        extra += [f"life left {d.wearout}%" if d.wearout is not None else ""]
        extra += [f"{d.power_on_hours} h" if d.power_on_hours is not None else ""]
        extra += [f"busy {d.busy}%" if d.busy is not None else ""]
        extra += [f"{k} {v}" for k, v in (("realloc", d.reallocated), ("pending", d.pending), ("uncorr", d.uncorrectable), ("media err", d.media_errors)) if v]
        print(f"  disk {d.devpath:<14} {d.model or '':<28} {d.health or '-'}  {', '.join(x for x in extra if x)} ({d.node})")
    if snap.pbs:
        p = snap.pbs
        print(f"\nPBS {p.name}: {'reachable' if p.reachable else 'UNREACHABLE ' + (p.error or '')} {p.version or ''}")
        bad = [f"{name}={state}" for name, state in p.services.items() if state == "failed"]
        print(f"  CPU {p.cpu}%, memory {percent(p.mem_used, p.mem_total)}%, root disk {percent(p.root_used, p.root_total)}% | updates {p.updates} | "
              f"services: {len(p.services)} ({', '.join(bad) or 'none failed'})")
        for ds in p.datastores.values():
            print(f"  datastore {ds.name}: {ds.used_percent}% of {_gib(ds.total)}, full by {_when(ds.full_date)} {ds.problem or ''}")
        for j in p.jobs.values():
            print(f"  {j.kind} {j.id}: {j.state or 'never ran'} (last {_when(j.last_run)}, next {_when(j.next_run)})")
        print(f"  failed tasks 24 h: {p.failed_tasks_24h}, backup groups: {len(p.last_backup)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="proxmox2mqtt", description="Read-only Proxmox VE monitor that pushes to MQTT.")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("run", help="run the monitor (default)")
    c = sub.add_parser("check", help="read Proxmox once and print what was found")
    c.add_argument("--json", action="store_true", help="print the raw snapshot as JSON")
    args = ap.parse_args(argv)

    try:
        cfg = load()
    except (ConfigError, OSError) as exc:
        print(f"Settings: {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # aiomqtt/paho can be chatty at INFO.
    logging.getLogger("aiomqtt").setLevel(logging.WARNING)
    try:
        cfg.check()
    except ConfigError as exc:
        if args.cmd == "check" or not cfg.web_port:
            print(f"Settings: {exc}", file=sys.stderr)
            return 2
        # First start, or settings broken: the web page lets someone fix them.
        try:
            asyncio.run(run_unconfigured(cfg, str(exc)))
        except KeyboardInterrupt:
            pass
        return 0

    try:
        if args.cmd == "check":
            return asyncio.run(_check(cfg, args.json))
        asyncio.run(run(cfg))
        return 0
    except UnsafeTokenError as exc:
        print(f"Refusing to start: {exc}", file=sys.stderr)
        return 3
    except ApiError as exc:
        print(f"Proxmox: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:  # a CA file that cannot be read, for one
        print(f"Cannot start: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
