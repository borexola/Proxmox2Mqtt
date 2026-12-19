"""Bugs found in review, one test each: the read-only check, false and missed alarms, repeated
notifications, entities that vanished from Home Assistant, the MQTT connection and the main loop."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
from pathlib import Path

import aiomqtt
import pytest
from aiohttp import web

import proxmox2mqtt.app as app
from proxmox2mqtt.app import Monitor, UnsafeTokenError, check_read_only, merge_pbs_backups, write_privileges
from proxmox2mqtt.config import ConfigError, load
from proxmox2mqtt.events import EVENT_TYPES, Detector, Limits
from proxmox2mqtt.model import Guest, Pbs, Snapshot
from proxmox2mqtt.pbs import PbsCollector
from proxmox2mqtt.proxmox import ApiClient, ApiError, Collector
from proxmox2mqtt.sinks.mqtt import MqttSink

from .fakes import GIB, NOW, FakeApi, FakePbs
from .test_monitor import Broker, cfg
from .test_sensors import ATA_SMART, NVME_SMART


def by(events):
    return {(e.event_type, e.object): e for e in events}


def pbs_cfg(**kw):
    return cfg(pbs_url="https://pbs:8007", pbs_token_id="m@pbs!t", pbs_token_secret="s", **kw)


# ---- the read-only check ------------------------------------------------------------------------


async def test_write_privilege_without_propagate_is_refused():
    # Proxmox answers {path: {privilege: propagate}}: 0 means "not passed on below", not "not held".
    assert write_privileges({"/vms/100": {"VM.PowerMgmt": 0, "VM.Audit": 0}}) == ["/vms/100: VM.PowerMgmt"]
    api = FakeApi()
    api.data["/access/permissions"]["/vms/100"] = {"VM.PowerMgmt": 0}
    with pytest.raises(UnsafeTokenError, match="VM.PowerMgmt"):
        await check_read_only(api)
    pbs = FakePbs()
    pbs.data["/access/permissions"]["/datastore/x"] = {"Datastore.Modify": False}
    with pytest.raises(UnsafeTokenError, match="Datastore.Modify"):
        await check_read_only(pbs)
    assert write_privileges({"/": "everything"}) != []  # an unknown shape is never called safe


async def test_token_without_any_privilege_is_reported():
    api = FakeApi()
    api.data["/access/permissions"] = {}
    with pytest.raises(ApiError, match="no privileges"):
        await check_read_only(api)
    # On PBS it shows as "unreachable" with the reason, and is tried again at the next read.
    m = Monitor(pbs_cfg(), FakeApi(), FakePbs())
    m.pbs_api.data["/access/permissions"] = {}
    snap = await m.read()
    assert not snap.pbs.reachable and "to the user and to the token" in snap.pbs.error
    m.pbs_api.data["/access/permissions"] = {"/": {"Sys.Audit": True}}
    assert (await m.read()).pbs.reachable


# ---- the API client -------------------------------------------------------------------------------


async def test_client_is_get_only_and_survives_a_non_json_answer():
    seen: list[str] = []

    async def handle(req: web.Request) -> web.Response:
        seen.append(f"{req.method} {req.path_qs} {req.headers.get('Authorization')}")
        if req.path.endswith("/html"):
            return web.Response(text="<html>502 Bad Gateway</html>", content_type="text/html")
        return web.json_response({"data": {"ok": 1}})

    server = web.Application()
    server.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(server)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        async with ApiClient(f"http://127.0.0.1:{port}", "PBSAPIToken=m@pbs!t:s", fingerprint=None, verify_tls=True, ca_file="", timeout=5,
                             product="PBS", role="Audit") as api:
            assert await api.get("/version") == {"ok": 1}
            with pytest.raises(ApiError, match="not JSON"):
                await api.get("/html")
    finally:
        await runner.cleanup()
    assert seen[0] == "GET /api2/json/version PBSAPIToken=m@pbs!t:s"
    assert all(s.startswith("GET ") for s in seen)
    # No way to send anything but GET.
    assert not [m for m in ("post", "put", "delete", "patch", "request") if hasattr(ApiClient, m)]


# ---- collector -------------------------------------------------------------------------------------


async def test_interface_without_active_is_down():
    api = FakeApi()
    col, det = Collector(cfg(), api), Detector(99.0)
    det.update(await col.read(now=NOW))
    del api.data["/nodes/pve/network"][0]["active"]  # Proxmox leaves the key out when the interface is down
    snap = await col.read(now=NOW + 30)
    assert snap.nodes["pve"].interfaces["enp3s0"].active is False
    ev = by(det.update(snap))
    assert ev[("interface_state", "node/pve")].message == "Network enp3s0 on pve went down"
    api.data["/nodes/pve/network"][0]["active"] = 1
    assert by(det.update(await col.read(now=NOW + 60)))[("interface_state", "node/pve")].severity == "info"


async def test_one_failed_request_does_not_drop_things():
    api = FakeApi()
    api.data["/nodes/pve/disks/lvmthin"][0]["used"] = int(1782 * GIB * 0.95)
    col, det = Collector(cfg(), api), Detector(90.0)
    first = by(det.update(await col.read(now=NOW)))
    assert ("thinpool_full", "thinpool/pve/pve/data") in first
    for path in ("/nodes/pve/disks/lvmthin", "/nodes/pve/network", "/nodes/pve/services"):
        api.status[path] = 596  # one timeout each
    snap = await col.read(now=NOW + 30)
    assert set(snap.thinpools) == {"pve_pve_data"} and set(snap.nodes["pve"].interfaces) == {"enp3s0", "vmbr0", "hostingbr0"}
    assert snap.nodes["pve"].services["pveproxy"].active == "active"
    assert det.update(snap) == []
    api.status.clear()
    assert det.update(await col.read(now=NOW + 60)) == []  # and no second "thin pool full"


async def test_silent_agent_keeps_file_systems_and_does_not_repeat_the_alarm():
    api = FakeApi()
    col, det = Collector(cfg(), api), Detector(90.0)
    assert ("guest_fs_full", "qemu/103") in by(det.update(await col.read(now=NOW)))
    api.status["/nodes/pve/qemu/103/agent/get-fsinfo"] = 500  # "QEMU guest agent is not running"
    api.status["/nodes/pve/qemu/103/config"] = 596
    col._slow_at = 1.0
    snap = await col.read(now=NOW + 300)
    vm = snap.guests["103"]
    assert vm.agent_ok is False and [f.mountpoint for f in vm.filesystems] == ["/", "/data"]
    assert (vm.onboot, vm.passthrough) == (True, ["hostpci0"])  # the failed config read changed nothing
    assert det.update(snap) == []
    api.status.clear()
    col._slow_at = 1.0
    assert det.update(await col.read(now=NOW + 600)) == []
    # A VM whose agent is switched off has no file systems to show.
    del api.data["/nodes/pve/qemu/103/status/current"]["agent"]
    api.data["/nodes/pve/qemu/103/config"]["agent"] = "0"
    col._slow_at = 1.0
    snap = await col.read(now=NOW + 900)
    assert snap.guests["103"].filesystems == [] and snap.guests["103"].agent_enabled is False


async def test_agent_setting_is_known_for_a_stopped_vm():
    api = FakeApi()
    api.resource("qemu/103")["status"] = "stopped"
    api.data["/nodes/pve/qemu/103/config"]["agent"] = "enabled=1,fstrim_cloned_disks=1"
    vm = (await Collector(cfg(), api).read(now=NOW)).guests["103"]
    assert vm.agent_enabled is True and vm.agent_ok is None and vm.filesystems == []


async def test_tasks_console_sessions_ignored_and_node_list_used():
    api = FakeApi()
    old_failure = {"upid": "UPID:pve:a:vzdump:old", "node": "pve", "type": "vzdump", "id": "", "status": "job errors", "starttime": NOW - 9000, "endtime": NOW - 8000}
    api.node_tasks = [old_failure]
    col, det = Collector(cfg(), api), Detector(99.0)
    snap = await col.read(now=NOW)
    assert snap.nodes["pve"].failed_tasks_24h == 1  # only the node's own list still knows it
    det.update(snap)
    # A closed console tab is not a failed task.
    api.data["/cluster/tasks"].append({"upid": "UPID:pve:b:vncproxy", "node": "pve", "type": "vncproxy", "id": "103", "status": "connection timed out",
                                       "starttime": NOW, "endtime": NOW + 5})
    # A failure that the short cluster list never showed.
    api.node_tasks.append({"upid": "UPID:pve:c:qmstart", "type": "qmstart", "id": "103", "status": "start failed: no such disk", "starttime": NOW + 1, "endtime": NOW + 2})
    snap = await col.read(now=NOW + 30)
    events = det.update(snap)
    assert [e.message for e in events] == ["Task qmstart 103 on pve: start failed: no such disk"]
    assert snap.nodes["pve"].failed_tasks_24h == 2
    assert det.update(await col.read(now=NOW + 60)) == []


async def test_node_task_list_appearing_later_is_a_baseline_not_news():
    api = FakeApi()
    col, det = Collector(cfg(), api), Detector(99.0)
    det.update(await col.read(now=NOW))  # the node list answered 404
    api.node_tasks = [{"upid": "UPID:pve:old", "type": "vzdump", "id": "", "status": "job errors", "starttime": NOW - 9000, "endtime": NOW - 8000}]
    assert det.update(await col.read(now=NOW + 30)) == []


async def test_backup_lists_are_kept_per_storage_and_templates_do_not_count():
    api = FakeApi()
    api.data["/cluster/resources"].append({"id": "storage/pve/usb", "type": "storage", "storage": "usb", "node": "pve", "status": "available",
                                           "plugintype": "dir", "content": "backup,iso", "shared": 0, "disk": GIB, "maxdisk": 100 * GIB})
    api.data["/nodes/pve/storage/usb/content?content=backup"] = [{"volid": "usb:backup/vzdump-lxc-105.tar.zst", "vmid": 105, "ctime": NOW - 3600}]
    api.data["/cluster/backup-info/not-backed-up"].append({"vmid": 9000, "type": "qemu", "name": "tmpl"})
    col = Collector(cfg(), api)
    snap = await col.read(now=NOW)
    assert snap.guests["105"].last_backup == NOW - 3600 and snap.guests["103"].last_backup == NOW - 30 * 3600
    assert snap.not_backed_up == ["CT 105 debian"]  # the template is not monitored, so it is not listed
    # The USB storage cannot be read once, then goes offline: what it held is still known.
    api.status["/nodes/pve/storage/usb/content?content=backup"] = 596
    col._backup_at = 1.0
    assert (await col.read(now=NOW + 900)).guests["105"].last_backup == NOW - 3600
    api.resource("storage/pve/usb")["status"] = "unknown"
    api.resource("lxc/105")["name"] = "renamed"
    col._backup_at = 1.0
    snap = await col.read(now=NOW + 1800)
    assert snap.guests["105"].last_backup == NOW - 3600 and snap.guests["103"].last_backup == NOW - 30 * 3600
    assert snap.not_backed_up == ["CT 105 renamed"] and snap.guests["105"].backed_up is False


async def test_smart_odd_temperature_ignored_and_failed_read_keeps_values():
    api = FakeApi()
    odd = json.loads(json.dumps(ATA_SMART))
    odd["attributes"][2]["raw"] = "171798691879"  # attribute 190 with more than a temperature packed in
    del odd["attributes"][3]  # no attribute 194
    api.data["/nodes/pve/disks/smart?disk=%2Fdev%2Fsdb"] = odd
    api.data["/nodes/pve/disks/smart?disk=%2Fdev%2Fnvme0n1"] = NVME_SMART
    col = Collector(cfg(), api)
    snap = await col.read(now=NOW)
    assert snap.disks["pve_SN0000002"].temperature is None and snap.disks["pve_SN0000002"].reallocated == 8
    assert snap.disks["pve_SN0000001"].temperature == 41.0
    api.status["/nodes/pve/disks/smart?disk=%2Fdev%2Fnvme0n1"] = 596
    col._disks_at = 1.0
    nvme = (await col.read(now=NOW + 600)).disks["pve_SN0000001"]
    assert (nvme.temperature, nvme.media_errors, nvme.available_spare) == (41.0, 0, 100)


async def test_node_pressure_and_container_swap():
    api = FakeApi()
    api.data["/nodes/pve/rrddata?timeframe=hour&cf=AVERAGE"] = [
        {"time": 1, "netin": 10, "netout": 5, "pressurecpusome": 12.5, "pressureiosome": 61.234, "pressurememorysome": 0}, {"time": 2}]
    api.data["/nodes/pve/lxc/220/status/current"] |= {"swap": 256 * 1024**2, "maxswap": 512 * 1024**2}
    col, det = Collector(cfg(), api), Detector(99.0)
    snap = await col.read(now=NOW)
    n = snap.nodes["pve"]
    assert (n.pressure_cpu, n.pressure_io, n.pressure_mem) == (12.5, 61.23, 0.0)
    assert (snap.guests["220"].swap_used, snap.guests["220"].swap_total) == (256 * 1024**2, 512 * 1024**2)
    ev = by(det.update(snap))
    assert ev[("node_pressure", "node/pve")].message == "pve is waiting on IO 61.23% of the time"
    sink, broker = MqttSink(cfg()), Broker()
    sink.update(snap, True)
    await sink.sync(broker.publish)
    assert json.loads(broker.retained["proxmox2mqtt/guest/220"])["swap_percent"] == 50.0
    assert "homeassistant/sensor/proxmox2mqtt/node_pve_pressure_io/config" in broker.retained
    assert "homeassistant/sensor/proxmox2mqtt/guest_220_swap_percent/config" in broker.retained
    assert "homeassistant/sensor/proxmox2mqtt/guest_103_swap_percent/config" not in broker.retained


async def test_zfs_pool_errors():
    api = FakeApi()
    api.data["/nodes/pve/disks/zfs"] = [{"name": "tank", "health": "ONLINE", "size": 100 * GIB, "alloc": 10 * GIB, "frag": 3}]
    detail = {"name": "tank", "state": "ONLINE", "errors": "No known data errors", "children": [
        {"name": "tank", "state": "ONLINE", "read": 0, "write": 0, "cksum": 0, "children": [
            {"name": "mirror-0", "state": "ONLINE", "read": 0, "write": 0, "cksum": 0, "children": [
                {"name": "sda", "state": "ONLINE", "read": 0, "write": 0, "cksum": 0, "leaf": 1},
                {"name": "sdb", "state": "ONLINE", "read": 0, "write": 0, "cksum": 0, "leaf": 1}]}]}]}
    api.data["/nodes/pve/disks/zfs/tank"] = detail
    col, det = Collector(cfg(), api), Detector(99.0)
    snap = await col.read(now=NOW)
    z = snap.zfs["pve_tank"]
    assert (z.errors, z.device_errors, z.data_errors) == ("No known data errors", 0, False)
    assert not [e for e in det.update(snap) if e.event_type == "zfs_health"]
    detail["children"][0]["children"][0]["children"][1]["cksum"] = 7
    detail["errors"] = "Permanent errors have been detected in the following files:"
    col._slow_at = 1.0
    snap = await col.read(now=NOW + 300)
    events = [e for e in det.update(snap) if e.event_type == "zfs_health"]
    assert [e.severity for e in events] == ["critical", "warning"] and "7 read, write or checksum errors (was 0)" in events[1].message
    sink, broker = MqttSink(cfg()), Broker()
    sink.update(snap, True)
    await sink.sync(broker.publish)
    assert json.loads(broker.retained["proxmox2mqtt/zfs/pve_tank"])["problem"] is True  # although the pool is still ONLINE


# ---- events ------------------------------------------------------------------------------------------


async def test_service_reload_is_not_an_alarm():
    api = FakeApi()
    api.data["/nodes/pve/services"].append({"name": "pvescheduler", "active-state": "inactive", "state": "dead", "unit-state": "enabled"})
    col, det = Collector(cfg(), api), Detector(99.0)
    first = by(det.update(await col.read(now=NOW)))
    assert first[("service_state", "node/pve")].message == "Service pvescheduler on pve is not running (inactive)"  # backups would never run
    api.data["/nodes/pve/services"][0]["active-state"] = "reloading"  # pveproxy, at log rotation
    assert det.update(await col.read(now=NOW + 30)) == []
    api.data["/nodes/pve/services"][0]["active-state"] = "active"
    assert det.update(await col.read(now=NOW + 60)) == []
    # Through a transient state into a real one: reported once, from the last settled state.
    api.data["/nodes/pve/services"][0]["active-state"] = "deactivating"
    assert det.update(await col.read(now=NOW + 90)) == []
    api.data["/nodes/pve/services"][0]["active-state"] = "failed"
    events = det.update(await col.read(now=NOW + 120))
    assert [(e.severity, e.message) for e in events] == [("critical", "Service pveproxy on pve: active -> failed")]
    api.data["/nodes/pve/services"][0]["active-state"] = "activating"
    assert det.update(await col.read(now=NOW + 150)) == []
    api.data["/nodes/pve/services"][0]["active-state"] = "active"
    assert [e.message for e in det.update(await col.read(now=NOW + 180))] == ["Service pveproxy on pve is running again"]


async def test_certificate_warning_escalates():
    api = FakeApi()
    api.data["/nodes/pve/certificates/info"][1]["notafter"] = NOW + 10 * 86400
    col, det = Collector(cfg(), api), Detector(99.0)

    async def cert_events(now):
        return [(e.severity, e.message) for e in det.update(await col.read(now=now)) if e.event_type == "certificate_expiring"]

    assert await cert_events(NOW) == [("warning", "The certificate of pve expires in 10 days")]
    assert await cert_events(NOW + 86400) == []
    assert await cert_events(NOW + 8 * 86400) == [("critical", "The certificate of pve expires in 2 days")]
    assert await cert_events(NOW + 9 * 86400) == []
    assert await cert_events(NOW + 11 * 86400) == [("critical", "The certificate of pve has expired")]
    assert await cert_events(NOW + 12 * 86400) == []


async def test_container_and_node_root_disk_full():
    api = FakeApi()
    api.resource("lxc/220")["disk"] = int(19.5 * GIB)  # of 20
    api.data["/nodes/pve/status"]["rootfs"] = {"used": 90 * GIB, "total": 94 * GIB}
    col, det = Collector(cfg(), api), Detector(90.0)
    ev = by(det.update(await col.read(now=NOW)))
    assert ev[("guest_fs_full", "lxc/220")].message == "CT 220 nginx: its root disk is 97.5% full"
    assert ev[("storage_full", "node/pve")].message == "The root disk of pve is 95.7% full"
    assert not [e for e in det.update(await col.read(now=NOW + 30)) if e.event_type in ("guest_fs_full", "storage_full")]
    api.resource("lxc/220")["disk"] = 5 * GIB
    assert ("guest_fs_ok", "lxc/220") in by(det.update(await col.read(now=NOW + 60)))

    # With a storage on the root file system ("local"), that storage's notification is the only one.
    api2 = FakeApi()
    api2.data["/nodes/pve/status"]["rootfs"] = {"used": 90 * GIB, "total": 94 * GIB}
    api2.data["/cluster/resources"].append({"id": "storage/pve/local", "type": "storage", "storage": "local", "node": "pve", "status": "available",
                                            "plugintype": "dir", "content": "iso,vztmpl", "disk": 90 * GIB, "maxdisk": 94 * GIB})
    full = [e.object for e in Detector(90.0).update(await Collector(cfg(), api2).read(now=NOW)) if e.event_type == "storage_full"]
    assert full == ["storage/pve/local"]


async def test_problems_already_there_at_start_are_reported():
    api = FakeApi()
    api.resource("storage/pve/data")["status"] = "unknown"
    api.data["/nodes/pve/storage/pbs/content?content=backup"][0]["verification"] = {"state": "failed"}
    ev = by(Detector(99.0).update(await Collector(cfg(), api).read(now=NOW)))
    assert ev[("storage_state", "storage/pve/data")].severity == "critical"
    assert ev[("backup_verify_failed", "qemu/103")].severity == "critical"


async def test_disk_wear_is_reported_once():
    api = FakeApi()
    api.data["/nodes/pve/disks/list"][0]["wearout"] = 8  # 8% of its life left
    col, det = Collector(cfg(), api), Detector(limits=Limits(storage_warn_percent=99, disk_wear_warn=90))
    ev = by(det.update(await col.read(now=NOW)))
    assert ev[("disk_wear", "disk/pve/SN0000001")].message == "KINGSTON SNV2S2000G /dev/nvme0n1 on pve has used 92% of its rated life"
    col._disks_at = 1.0
    assert det.update(await col.read(now=NOW + 600)) == []


def test_every_event_type_is_announced_to_home_assistant():
    # Home Assistant drops an event whose type is not in the entity's event_types.
    source = (Path(app.__file__).parent / "events.py").read_text()
    used = set(re.findall(r'Event\(\s*"([a-z_]+)"', source)) | set(re.findall(r'"((?:[a-z]+_)+(?:full|ok|high|pressure|wear))"', source))
    assert used and used <= set(EVENT_TYPES), used - set(EVENT_TYPES)


# ---- Proxmox Backup Server -------------------------------------------------------------------------------


async def test_pbs_estimated_full_date_in_the_past_means_never():
    api = FakePbs()
    api.data["/status/datastore-usage"][0]["estimated-full-date"] = NOW - 5 * 86400  # the use is going down
    pc, det = PbsCollector(pbs_cfg(), api), Detector()
    p = await pc.read(now=NOW)
    assert p.datastores["tank"].full_date is None
    assert not [e for e in det.update(Snapshot(time=NOW, pbs=p)) if e.event_type == "pbs_datastore"]
    api.data["/status/datastore-usage"][0]["estimated-full-date"] = 0
    assert (await pc.read(now=NOW + 30)).datastores["tank"].full_date is None


async def test_pbs_outage_keeps_entities_and_does_not_repeat_notifications():
    api = FakePbs()
    api.data["/admin/verify"][0] |= {"last-run-state": "verification failed", "last-run-endtime": NOW - 100}
    pc, det = PbsCollector(pbs_cfg(), api), Detector()
    first = det.update(Snapshot(time=NOW, pbs=await pc.read(now=NOW)))
    assert [e.event_type for e in first if e.event_type.startswith("pbs")] == ["pbs_job_failed"]
    sink, broker = MqttSink(pbs_cfg()), Broker()
    sink.update(Snapshot(time=NOW, pbs=await pc.read(now=NOW)), True)
    await sink.sync(broker.publish)
    topics = {t for t in broker.retained if "pbs_pbs" in t}

    api.fail = "connection refused"
    down = await pc.read(now=NOW + 30)
    assert not down.reachable and set(down.datastores) == {"tank"} and "verify_v-weekly" in down.jobs
    assert [e.event_type for e in det.update(Snapshot(time=NOW + 30, pbs=down))] == ["pbs_unreachable"]
    sink.update(Snapshot(time=NOW + 30, pbs=down), True)
    await sink.sync(broker.publish)
    assert {t for t in broker.retained if "pbs_pbs" in t} == topics  # no entity was removed from Home Assistant
    conf = json.loads(broker.retained["homeassistant/sensor/proxmox2mqtt/pbs_pbs_ds_tank_used_percent/config"])
    gate = conf["availability"][-1]
    assert gate["topic"] == "proxmox2mqtt/pbs/pbs" and conf["availability_mode"] == "all"
    from .test_monitor import render

    assert render(gate["value_template"], broker.retained[gate["topic"]]) == "offline"
    reach = json.loads(broker.retained["homeassistant/binary_sensor/proxmox2mqtt/pbs_pbs_reachable/config"])
    assert reach["availability"] == [{"topic": "proxmox2mqtt/status"}] and render(reach["value_template"], broker.retained[reach["state_topic"]]) == "OFF"

    api.fail = None
    back = det.update(Snapshot(time=NOW + 60, pbs=await pc.read(now=NOW + 60)))
    assert [e.event_type for e in back] == ["pbs_recovered"]  # the failed verify job is not announced again


async def test_pbs_services_updates_namespaces_and_push_sync_jobs():
    api = FakePbs()
    api.data["/nodes/localhost/status"] |= {"swap": {"used": GIB, "total": 2 * GIB}, "loadavg": [0.5, 0.4, 0.3], "wait": 0.031,
                                             "current-kernel": {"release": "6.17.2-1-pve"}}
    api.data["/nodes/localhost/services"] = [{"name": "proxmox-backup", "state": "running"}, {"name": "proxmox-backup-proxy", "state": "running"},
                                             {"name": "postfix", "state": "running"}]
    api.data["/nodes/localhost/apt/update"] = [{"Package": "proxmox-backup-server"}]
    api.data["/admin/datastore"] = [{"store": "tank", "mount-status": "nonremovable"}]
    api.data["/admin/datastore/tank/namespace"] = [{"ns": ""}, {"ns": "lab"}]
    api.data["/admin/datastore/tank/groups?ns=lab"] = [{"backup-type": "vm", "backup-id": "103", "last-backup": NOW - 3600},
                                                          {"backup-type": "vm", "backup-id": "300", "last-backup": NOW - 7200}]
    api.data["/admin/sync?sync-direction=all"] = [{"id": "push-offsite", "store": "tank", "last-run-state": "OK", "last-run-endtime": NOW - 50}]
    pc, det = PbsCollector(pbs_cfg(), api), Detector()
    p = await pc.read(now=NOW)
    assert (p.swap_used, p.load1, p.iowait, p.kernel, p.updates) == (GIB, 0.5, 3.1, "6.17.2-1-pve", 1)
    assert p.last_backup["vm/103"] == NOW - 3600 and p.last_backup["vm/300"] == NOW - 7200 and p.last_backup["ct/220"] == NOW - 10 * 3600
    assert "sync_push-offsite" in p.jobs and p.datastores["tank"].maintenance is None
    det.update(Snapshot(time=NOW, pbs=p))

    api.data["/nodes/localhost/services"][2]["state"] = "failed"
    api.data["/admin/datastore"][0]["maintenance"] = "type=read-only,message=moving disks"
    api.data["/status/datastore-usage"][0]["gc-status"]["still-bad"] = 3
    api.data["/nodes/localhost/status"]["root"] = {"used": int(7.6 * GIB), "total": 8 * GIB}
    p = await pc.read(now=NOW + 30)
    events = det.update(Snapshot(time=NOW + 30, pbs=p))
    assert {(e.event_type, e.severity, e.message) for e in events} == {
        ("pbs_service", "warning", "Service postfix on backup server pbs is failed"),
        ("pbs_datastore", "warning", "Datastore tank on pbs: maintenance mode: read-only"),
        ("pbs_datastore", "critical", "Datastore tank on pbs holds 3 corrupt chunks: backups using them cannot be restored"),
        ("storage_full", "warning", "The root disk of backup server pbs is 95% full"),
    }
    assert det.update(Snapshot(time=NOW + 60, pbs=await pc.read(now=NOW + 60))) == []
    api.data["/nodes/localhost/services"][2]["state"] = "running"
    del api.data["/admin/datastore"][0]["maintenance"]
    msgs = [e.message for e in det.update(Snapshot(time=NOW + 90, pbs=await pc.read(now=NOW + 90)))]
    assert msgs == ["Service postfix on backup server pbs is running again", "Datastore tank on pbs is fine again"]

    # A server older than 3.3 refuses the sync-direction parameter: ask the old way from then on.
    old = FakePbs()
    old.status["/admin/sync?sync-direction=all"] = 400
    old.data["/admin/sync"] = [{"id": "pull-1", "store": "tank"}]
    pc2 = PbsCollector(pbs_cfg(), old)
    assert "sync_pull-1" in (await pc2.read(now=NOW)).jobs
    await pc2.read(now=NOW + 30)
    assert old.calls.count("/admin/sync?sync-direction=all") == 1


def test_newer_backup_on_pbs_drops_the_old_verification():
    snap = Snapshot(time=NOW, pbs=Pbs(name="pbs", reachable=True, last_backup={"vm/103": NOW - 100}))
    snap.guests["103"] = Guest(103, "qemu", "win", "pve", "running", last_backup=NOW - 90000, last_backup_verified="failed")
    merge_pbs_backups(snap)
    assert (snap.guests["103"].last_backup, snap.guests["103"].last_backup_verified) == (NOW - 100, None)


# ---- MQTT ------------------------------------------------------------------------------------------------


async def test_mqtt_entities_stay_when_a_value_is_missing_once():
    api = FakeApi()
    api.data["/nodes/pve/disks/smart?disk=%2Fdev%2Fsdb"] = ATA_SMART
    col, sink, broker = Collector(cfg(), api), MqttSink(cfg()), Broker()
    snap = await col.read(now=NOW)
    from proxmox2mqtt.sensors import TEMPERATURE, Reading

    snap.nodes["pve"].sensors = [Reading("temp_board_1", "Board SYSTIN temperature", TEMPERATURE, 33.0)]
    sink.update(snap, True)
    await sink.sync(broker.publish)
    wanted = ["homeassistant/sensor/proxmox2mqtt/disk_pve_SN0000002_temperature/config", "homeassistant/sensor/proxmox2mqtt/node_pve_hw_temp_board_1/config",
              "homeassistant/sensor/proxmox2mqtt/guest_103_fs_fullest/config", "homeassistant/binary_sensor/proxmox2mqtt/guest_103_agent/config",
              "homeassistant/sensor/proxmox2mqtt/guest_103_passthrough/config"]
    assert all(t in broker.retained for t in wanted)

    # Next read: the SMART read fails on a disk seen for the first time by a fresh collector, the board sensor glitches, the VM is stopped.
    api.resource("qemu/103")["status"] = "stopped"
    del api.data["/nodes/pve/disks/smart?disk=%2Fdev%2Fsdb"]
    snap2 = await Collector(cfg(), api).read(now=NOW + 30)
    assert snap2.disks["pve_SN0000002"].temperature is None and not snap2.guests["103"].filesystems
    snap2.guests["103"].agent_enabled = None
    snap2.guests["103"].passthrough = []
    sink.update(snap2, True)
    await sink.sync(broker.publish)
    assert all(t in broker.retained for t in wanted)
    from .test_monitor import render

    conf = json.loads(broker.retained[wanted[1]])
    assert render(conf["value_template"], broker.retained[conf["state_topic"]]) == "None"  # Home Assistant: unknown
    conf = json.loads(broker.retained[wanted[4]])
    assert render(conf["value_template"], broker.retained[conf["state_topic"]]) == "none"

    # A guest that is really gone takes its entities with it.
    api.data["/cluster/resources"].remove(api.resource("qemu/103"))
    sink.update(await Collector(cfg(), api).read(now=NOW + 60), True)
    await sink.sync(broker.publish)
    assert not [t for t in broker.retained if "guest_103" in t] and "guest_103" not in sink._kept


async def test_mqtt_entity_ids_for_new_home_assistant():
    sink, broker = MqttSink(cfg()), Broker()
    sink.update(await Collector(cfg(), FakeApi()).read(now=NOW), True)
    await sink.sync(broker.publish)
    for topic, payload in broker.retained.items():
        if topic.startswith("homeassistant/"):
            conf, component = json.loads(payload), topic.split("/")[1]
            assert re.fullmatch(rf"{component}\.[a-z0-9_]+", conf["default_entity_id"]), conf["default_entity_id"]
    conf = json.loads(broker.retained["homeassistant/sensor/proxmox2mqtt/disk_pve_SN0000002_wearout/config"]) if \
        "homeassistant/sensor/proxmox2mqtt/disk_pve_SN0000002_wearout/config" in broker.retained else \
        json.loads(broker.retained["homeassistant/sensor/proxmox2mqtt/disk_pve_SN0000001_wearout/config"])
    assert conf["default_entity_id"] == "sensor.proxmox2mqtt_disk_pve_sn0000001_wearout"


def test_mqtt_owned_topics_with_a_discovery_prefix_of_several_levels():
    sink = MqttSink(cfg(mqtt_discovery="ha/discovery"))
    assert sink._owned("ha/discovery/sensor/proxmox2mqtt/guest_1_cpu/config")
    assert not sink._owned("ha/discovery/sensor/other/guest_1_cpu/config")
    assert sink._owned("proxmox2mqtt/guest/1") and not sink._owned("proxmox2mqtt/events")
    one = MqttSink(cfg())
    assert one._owned("homeassistant/sensor/proxmox2mqtt/x/config") and not one._owned("homeassistant/sensor/zigbee/proxmox2mqtt/config")


class FakeClient:
    """Enough of aiomqtt.Client for the sink's listener."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue()
        self.subscribed: list[str] = []
        self.published: list[tuple[str, str, int, bool]] = []

    async def subscribe(self, topic: str) -> None:
        self.subscribed.append(topic)

    async def publish(self, topic, payload, qos=0, retain=False) -> None:
        self.published.append((topic, payload, qos, retain))

    @property
    def messages(self):
        return self

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.queue.get()


class Msg:
    def __init__(self, topic: str, payload: bytes) -> None:
        self.topic, self.payload, self.retain = topic, payload, False


async def test_mqtt_says_online_again_after_a_stale_last_will():
    sink, client = MqttSink(cfg()), FakeClient()
    await sink.sync(client.publish)
    assert ("proxmox2mqtt/status", "online", 0, True) in client.published
    client.published.clear()
    listener = asyncio.create_task(sink._listen(client))
    # The broker notices only now that an earlier connection died, and publishes its last will.
    await client.queue.put(Msg("proxmox2mqtt/status", b"offline"))
    await asyncio.sleep(0.01)
    assert client.subscribed == ["proxmox2mqtt/status", "homeassistant/status"] and sink.changed.is_set()
    await sink.sync(client.publish)
    assert client.published == [("proxmox2mqtt/status", "online", 0, True)]
    # Its own "online" coming back changes nothing.
    client.published.clear()
    sink.changed.clear()
    await client.queue.put(Msg("proxmox2mqtt/status", b"online"))
    await asyncio.sleep(0.01)
    assert not sink.changed.is_set()
    # Home Assistant restarting: everything is announced again.
    await client.queue.put(Msg("homeassistant/status", b"online"))
    await asyncio.sleep(0.01)
    assert sink._sent == {} and sink.changed.is_set()
    # On shutdown "offline" is the last word: its echo is not answered, and nothing more is sent.
    sink._client = client
    await sink.close()
    assert client.published[-1] == ("proxmox2mqtt/status", "offline", 1, True)
    client.published.clear()
    sink.changed.clear()
    await client.queue.put(Msg("proxmox2mqtt/status", b"offline"))
    await asyncio.sleep(0.01)
    await sink.sync(client.publish)
    assert client.published == [] and not sink.changed.is_set()
    listener.cancel()
    await asyncio.gather(listener, return_exceptions=True)


async def test_mqtt_sync_survives_home_assistant_restarting_meanwhile():
    sink = MqttSink(cfg())
    sink._sent = {"proxmox2mqtt/guest/999": "{}", "proxmox2mqtt/guest/998": "{}"}  # leftovers to clear
    sent: list[str] = []

    async def publish(topic, payload, qos=0, retain=False):
        sent.append(topic)
        if topic == "proxmox2mqtt/guest/999":
            sink._sent.clear()  # what the birth message of Home Assistant does

    await sink.sync(publish)  # was: KeyError, which ended the service
    assert "proxmox2mqtt/status" in sent


async def test_mqtt_notification_is_kept_when_sending_fails():
    from proxmox2mqtt.events import Event

    sink = MqttSink(cfg())
    sink.notify([Event("guest_state", "warning", "lxc/220", "first", 1.0), Event("guest_state", "warning", "lxc/220", "second", 2.0)])
    calls: list[tuple[str, int]] = []
    fail = True

    async def publish(topic, payload, qos=0, retain=False):
        if topic.endswith("/events"):
            calls.append((json.loads(payload)["message"], qos))
            if fail:
                raise aiomqtt.MqttError("gone")

    with pytest.raises(aiomqtt.MqttError):
        await sink.sync(publish)
    assert [e.message for e in sink._events] == ["first", "second"]
    fail = False
    await sink.sync(publish)
    assert calls == [("first", 1), ("first", 1), ("second", 1)] and not sink._events  # confirmed delivery, in order


# ---- settings ------------------------------------------------------------------------------------------------


def test_config_errors_are_explained(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text('poll = 30\n[pve\nurl = "x"\n')
    with pytest.raises(ConfigError, match="not valid TOML"):
        load(bad, {})
    with pytest.raises(ConfigError, match="mqtt_discovery"):
        cfg(mqtt_discovery="homeassistant/#").check()
    cfg(mqtt_discovery="ha/discovery").check()
    cfg(mqtt_discovery="").check()
    with pytest.raises(ConfigError, match="pve_ca_file"):
        cfg(pve_ca_file=str(tmp_path / "missing.pem")).check()
    with pytest.raises(ConfigError, match="mqtt_port"):
        cfg(mqtt_port=0).check()
    f = tmp_path / "c.toml"
    f.write_text("disk_wear_warn = 80\nfan_stop_warn = false\n")
    c = load(f, {})
    assert (c.disk_wear_warn, c.fan_stop_warn) == (80.0, False)
    assert (app.limits(c).disk_wear_warn, app.limits(c).fan_stop_warn) == (80.0, False)


# ---- the main loop ----------------------------------------------------------------------------------------------


class RecordingSink:
    name = "recording"

    def __init__(self, stop_after: int) -> None:
        self.updates: list[tuple[bool, bool]] = []
        self.events: list = []
        self.stop_after = stop_after
        self.closed = False

    async def run(self) -> None:
        await asyncio.Event().wait()

    def update(self, snapshot, api_ok) -> None:
        self.updates.append((snapshot is not None, api_ok))
        if len(self.updates) >= self.stop_after:
            os.kill(os.getpid(), signal.SIGTERM)

    def notify(self, events) -> None:
        self.events.extend(events)

    async def close(self) -> None:
        self.closed = True


async def test_run_survives_an_unexpected_error(monkeypatch):
    class OddMonitor:
        reads = 0

        def __init__(self, *a) -> None:
            pass

        async def read(self):
            OddMonitor.reads += 1
            if OddMonitor.reads == 1:
                raise TypeError("'NoneType' object is not iterable")  # an answer in a shape nobody expected
            return Snapshot(time=NOW)

    monkeypatch.setattr(app, "Monitor", OddMonitor)
    sink = RecordingSink(stop_after=2)
    await asyncio.wait_for(app.run(cfg(poll=0.01), [sink]), 10)
    assert sink.updates == [(False, False), (True, True)] and sink.closed
    kinds = [e.event_type for e in sink.events]
    assert kinds == ["api_unreachable", "api_recovered", "monitor_started"]
    assert "TypeError" in sink.events[0].message


async def test_run_stops_at_once_while_a_read_hangs(monkeypatch):
    started = asyncio.Event()

    class HangingMonitor:
        def __init__(self, *a) -> None:
            pass

        async def read(self):
            started.set()
            await asyncio.sleep(3600)

    monkeypatch.setattr(app, "Monitor", HangingMonitor)
    sink = RecordingSink(stop_after=99)
    running = asyncio.create_task(app.run(cfg(), [sink]))
    await asyncio.wait_for(started.wait(), 5)
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(running, 5)
    assert sink.closed and sink.updates == []


async def test_unsafe_token_still_stops_the_monitor(monkeypatch):
    class UnsafeMonitor:
        def __init__(self, *a) -> None:
            pass

        async def read(self):
            raise UnsafeTokenError("can change things")

    monkeypatch.setattr(app, "Monitor", UnsafeMonitor)
    with pytest.raises(UnsafeTokenError):
        await asyncio.wait_for(app.run(cfg(), [RecordingSink(stop_after=99)]), 5)
