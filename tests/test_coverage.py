"""Everything beyond the basics: services, network, pools, tasks, guest details, backups, PBS, more sensors."""

from __future__ import annotations

import json

from proxmox2mqtt.app import Monitor, merge_pbs_backups
from proxmox2mqtt.events import Detector, Limits
from proxmox2mqtt.pbs import PbsCollector
from proxmox2mqtt.proxmox import Collector
from proxmox2mqtt.sensors import HostSensors
from proxmox2mqtt.sinks.mqtt import MqttSink

from .fakes import GIB, NOW, FakeApi, FakePbs
from .test_monitor import Broker, cfg, render
from .test_sensors import fake_sys, write


def by(events):
    return {(e.event_type, e.object): e for e in events}


async def test_collector_reads_the_rest():
    api = FakeApi()
    s = await Collector(cfg(), api).read(now=NOW)
    n = s.nodes["pve"]
    assert n.services["corosync"].active == "inactive" and n.services["pveproxy"].active == "active"
    assert set(n.interfaces) == {"enp3s0", "vmbr0", "hostingbr0"}  # tap devices skipped
    assert n.cert_expires == NOW + 700 * 86400
    assert n.failed_tasks_24h == 0
    assert s.thinpools["pve_pve_data"].meta_percent == 12.5
    assert s.quorate is None  # single node, no cluster entry
    vm, ct, stopped = s.guests["103"], s.guests["220"], s.guests["105"]
    assert (vm.qmp_status, vm.agent_enabled, vm.mem_host, vm.pressure_cpu) == ("running", True, 7 * GIB, 1.5)
    assert ct.pressure_io == 3.0 and stopped.pressure_io is None
    assert (vm.onboot, vm.passthrough, vm.snapshots, vm.oldest_snapshot) == (True, ["hostpci0"], 1, NOW - 90 * 86400)
    assert (ct.onboot, stopped.onboot, ct.snapshots) == (True, False, 0)
    assert [f.mountpoint for f in vm.filesystems] == ["/", "/data"] and vm.agent_ok is True
    assert vm.fullest_fs.mountpoint == "/data" and vm.fullest_fs.used_percent == 95.0
    assert (vm.last_backup, vm.last_backup_verified) == (NOW - 30 * 3600, "ok")  # the newest one
    assert (ct.backed_up, stopped.backed_up) == (True, False)
    assert s.not_backed_up == ["CT 105 debian"] and s.backup_jobs == 1
    # Slow data is read once and kept.
    s2 = await Collector(cfg(), api).read(now=NOW)
    assert s2.guests["103"].snapshots == 1
    assert "cipassword" not in json.dumps(s.to_dict())


async def test_slow_tiers_are_kept_between_reads():
    api = FakeApi()
    col = Collector(cfg(), api)
    await col.read(now=NOW)
    calls = len(api.calls)
    s = await col.read(now=NOW + 30)
    later = api.calls[calls:]
    assert not [c for c in later if c.endswith(("/config", "/snapshot", "get-fsinfo", "content=backup", "/disks/list", "/apt/update"))]
    assert s.guests["103"].snapshots == 1 and s.guests["103"].last_backup == NOW - 30 * 3600 and s.disks


async def test_agent_not_answering_and_403():
    api = FakeApi()
    del api.data["/nodes/pve/qemu/103/agent/get-fsinfo"]  # 404 like "agent not running"
    s = await Collector(cfg(), api).read(now=NOW)
    assert s.guests["103"].agent_ok is False and s.guests["103"].filesystems == []


async def test_events_for_the_rest():
    api = FakeApi()
    col = Collector(cfg(), api)
    det = Detector(limits=Limits(storage_warn_percent=99, backup_max_age_hours=36, cert_warn_days=14, pressure_warn=50))
    first = by(det.update(await col.read(now=NOW)))
    assert ("backup_missing", "backup") in first
    assert ("guest_fs_full", "qemu/103") not in first  # 95% < 99%

    api.data["/nodes/pve/services"][0]["active-state"] = "failed"  # pveproxy
    api.data["/nodes/pve/network"][0]["active"] = 0  # enp3s0
    api.data["/nodes/pve/disks/lvmthin"][0]["metadata_used"] = int(15 * GIB)
    api.data["/cluster/tasks"].append({"upid": "UPID:pve:9:9:9:vzdump::root@pam:", "node": "pve", "type": "vzdump", "id": "",
                                       "status": "job errors", "starttime": NOW, "endtime": NOW + 20})
    api.data["/nodes/pve/qemu/103/status/current"] |= {"qmpstatus": "io-error", "pressureiosome": 80.0}
    api.data["/nodes/pve/certificates/info"][1]["notafter"] = NOW + 5 * 86400
    api.data["/cluster/backup-info/not-backed-up"].append({"vmid": 220, "type": "lxc", "name": "nginx"})
    col._disks_at = col._backup_at = 1.0  # force the slow reads
    ev = by(det.update(await col.read(now=NOW + 30)))
    assert ev[("service_state", "node/pve")].severity == "critical"
    assert ev[("interface_state", "node/pve")].message == "Network enp3s0 on pve went down"
    assert ev[("thinpool_full", "thinpool/pve/pve/data")].message.endswith("metadata 93.8% full")
    assert ev[("task_failed", "task/pve/vzdump")].severity == "critical"
    assert ev[("guest_error", "qemu/103")].severity == "critical"
    assert ev[("guest_pressure", "qemu/103")].message == "VM 103 win is waiting on IO 80% of the time"
    assert ev[("certificate_expiring", "node/pve")].message == "The certificate of pve expires in 5 days"
    assert ev[("backup_missing", "backup")].message == "No backup job covers: CT 220 nginx"
    # The same state again: nothing new.
    assert not [e for e in det.update(await col.read(now=NOW + 60)) if e.event_type != "task_failed"]
    # The backup of 103 (30 h old) goes stale after 36 h.
    stale = by(det.update(await col.read(now=NOW + 7 * 3600)))
    assert ("backup_stale", "qemu/103") in stale and ("backup_stale", "lxc/220") not in stale


async def test_counter_events():
    api = FakeApi()
    det = Detector()
    col = Collector(cfg(), api)
    s1 = await col.read(now=NOW)
    from proxmox2mqtt.sensors import COUNT, Reading

    s1.nodes["pve"].sensors = [Reading("cpu_throttle_package", "x", COUNT, 10), Reading("mem_errors_corrected", "x", COUNT, 0)]
    det.update(s1)
    s2 = await col.read(now=NOW + 30)
    s2.nodes["pve"].sensors = [Reading("cpu_throttle_package", "x", COUNT, 15), Reading("mem_errors_corrected", "x", COUNT, 2)]
    ev = by(det.update(s2))
    assert "5 new events" in ev[("cpu_throttle", "node/pve")].message
    assert ev[("memory_errors", "node/pve")].severity == "warning"
    s3 = await col.read(now=NOW + 60)
    s3.nodes["pve"].sensors = [Reading("cpu_throttle_package", "x", COUNT, 30), Reading("mem_errors_corrected", "x", COUNT, 2)]
    assert ("cpu_throttle", "node/pve") not in by(det.update(s3))  # once per hour


async def test_pbs():
    pbs_api = FakePbs()
    pc = PbsCollector(cfg(pbs_url="https://pbs:8007", pbs_token_id="m@pbs!t", pbs_token_secret="s"), pbs_api)
    p = await pc.read(now=NOW)
    assert p.reachable and p.version == "4.1.2"
    ds = p.datastores["tank"]
    assert (ds.used_percent, ds.full_date, ds.gc_pending) == (63.5, NOW + 400 * 86400, 5 * GIB)
    assert set(p.jobs) == {"gc_tank", "verify_v-weekly", "prune_default-tank"}
    assert p.last_backup == {"vm/103": NOW - 20 * 3600, "ct/220": NOW - 10 * 3600, "host/desktop": NOW - 5 * 3600}
    assert p.failed_tasks_24h == 0

    det = Detector()
    from proxmox2mqtt.model import Snapshot

    snap = Snapshot(time=NOW, pbs=p)
    det.update(snap)
    pbs_api.data["/admin/verify"][0] |= {"last-run-state": "verification failed - 1 snapshot", "last-run-endtime": NOW + 100}
    pbs_api.data["/status/datastore-usage"][0] |= {"estimated-full-date": NOW + 10 * 86400, "error": "datastore not mounted"}
    pbs_api.tasks = [{"upid": "UPID:pbs:1", "worker_type": "backup", "worker_id": "tank:vm/103", "status": "connection error",
                      "starttime": NOW, "endtime": NOW + 50}]
    events = det.update(Snapshot(time=NOW + 30, pbs=await pc.read(now=NOW + 30)))
    ev = by(events)
    assert ev[("pbs_job_failed", "pbs/pbs")].message == "Verify job v-weekly (tank) failed: verification failed - 1 snapshot"
    assert ev[("pbs_task_failed", "pbs/pbs")].severity == "critical"
    msgs = [e.message for e in events if e.event_type == "pbs_datastore"]
    assert msgs == ["Datastore tank on pbs: datastore not mounted", "Datastore tank on pbs will be full in about 10 days"]
    assert not det.update(Snapshot(time=NOW + 31, pbs=await pc.read(now=NOW + 31)))  # nothing new

    pbs_api.fail = "connection refused"
    ev = by(det.update(Snapshot(time=NOW + 60, pbs=await pc.read(now=NOW + 60))))
    assert ev[("pbs_unreachable", "pbs/pbs")].severity == "critical"
    pbs_api.fail = None
    assert ("pbs_recovered", "pbs/pbs") in by(det.update(Snapshot(time=NOW + 90, pbs=await pc.read(now=NOW + 90))))


async def test_monitor_merges_pbs_and_checks_both_tokens():
    c = cfg(pbs_url="https://pbs:8007", pbs_token_id="m@pbs!t", pbs_token_secret="s")
    m = Monitor(c, FakeApi(), FakePbs())
    snap = await m.read()
    assert snap.pbs.reachable
    # PBS knows a newer backup of 103 (20 h) than the PVE storage list (30 h).
    assert snap.guests["103"].last_backup == NOW - 20 * 3600

    m2 = Monitor(c, FakeApi(), FakePbs())
    m2.pbs_api.data["/access/permissions"]["/datastore"]["Datastore.Modify"] = True
    import pytest

    from proxmox2mqtt.app import UnsafeTokenError

    with pytest.raises(UnsafeTokenError, match="PBS"):
        await m2.read()


def test_merge_without_pbs_is_a_no_op():
    from proxmox2mqtt.model import Snapshot

    merge_pbs_backups(Snapshot(time=0))


def test_more_host_sensors(tmp_path):
    root = fake_sys(tmp_path)
    for i, khz in enumerate([800_000, 5_400_000]):
        write(root, f"devices/system/cpu/cpu{i}/cpufreq/scaling_cur_freq", str(khz))
        write(root, f"devices/system/cpu/cpu{i}/thermal_throttle/core_throttle_count", "3")
        write(root, f"devices/system/cpu/cpu{i}/thermal_throttle/package_throttle_count", "7")
        write(root, f"devices/system/cpu/cpu{i}/topology/physical_package_id", "0")
    write(root, "devices/system/edac/mc/mc0/ce_count", "2")
    write(root, "devices/system/edac/mc/mc0/ue_count", "0")
    write(root, "class/hwmon/hwmon3/in0_label", "Vcore")
    write(root, "class/hwmon/hwmon3/in0_input", "1100")
    write(root, "class/hwmon/hwmon3/in1_input", "3300")  # unlabelled: skipped
    write(root, "block/sda/stat", "100 0 1000 0 50 0 2000 0 0 100 0")
    write(root, "block/loop0/stat", "1 0 1 0 1 0 1 0 0 1 0")
    hs = HostSensors(str(root))
    r = {x.key: x for x in hs.read(now=1.0)}
    assert (r["cpu_freq_avg"].value, r["cpu_freq_max"].value) == (3100, 5400)
    assert (r["cpu_throttle_package"].value, r["cpu_throttle_core"].value) == (7, 6)
    assert (r["mem_errors_corrected"].value, r["mem_errors_uncorrected"].value) == (2, 0)
    assert r["volt_nct6798_nct6775_656_0"].value == 1.1 and r["volt_nct6798_nct6775_656_0"].unit == "V"
    assert not [k for k in r if k.startswith("volt_") and k.endswith("_1")]
    assert hs.read_block(now=10.0) == {}
    write(root, "block/sda/stat", "200 0 3048 0 60 0 4048 0 0 600 0")
    b = hs.read_block(now=12.0)
    assert set(b) == {"sda"}
    assert (b["sda"].read_rate, b["sda"].write_rate, b["sda"].busy) == (524288.0, 524288.0, 25.0)


async def test_disk_io_attached_to_disks(tmp_path):
    root = fake_sys(tmp_path)
    write(root, "block/sdb/stat", "100 0 1000 0 50 0 2000 0 0 100 0")
    api = FakeApi()
    hs = HostSensors(str(root))
    col = Collector(cfg(), api, hs)
    await col.read(now=NOW)
    write(root, "block/sdb/stat", "200 0 3048 0 60 0 4048 0 0 600 0")
    s = await col.read(now=NOW + 30)
    sdb = s.disks["pve_SN0000002"]
    assert sdb.read_rate is not None and sdb.busy is not None
    assert col._disks["pve_SN0000002"].read_rate is None  # the cached copy is not changed


async def test_mqtt_entities_for_the_rest():
    c = cfg(pbs_url="https://pbs:8007", pbs_token_id="m@pbs!t", pbs_token_secret="s")
    m = Monitor(c, FakeApi(), FakePbs())
    snap = await m.read()
    sink, broker = MqttSink(c), Broker()
    sink.update(snap, True)
    await sink.sync(broker.publish)
    r = broker.retained

    def value(oid: str, component: str = "sensor") -> str:
        conf = json.loads(r[f"homeassistant/{component}/proxmox2mqtt/{oid}/config"])
        return render(conf["value_template"], r[conf["state_topic"]])

    assert value("node_pve_services", "binary_sensor") == "OFF"
    assert value("node_pve_services_not_active") == "corosync"
    assert value("node_pve_if_vmbr0", "binary_sensor") == "ON"
    assert value("node_pve_cert_expires").startswith("2028-12-")
    assert value("thin_pve_pve_data_meta") == "12.5"
    assert value("guest_103_fs_fullest") == "95.0"
    assert value("guest_103_agent", "binary_sensor") == "ON"
    assert value("guest_103_last_backup").startswith("2027-01-")
    assert value("guest_103_backup_problem", "binary_sensor") == "OFF"
    assert value("guest_105_backup_problem", "binary_sensor") == "ON"  # no job covers it
    assert value("guest_103_passthrough") == "hostpci0"
    assert value("guest_103_pressure_cpu") == "1.5"
    assert value("not_backed_up") == "1"
    assert value("pbs_pbs_reachable", "binary_sensor") == "ON"
    assert value("pbs_pbs_ds_tank_used_percent") == "63.5"
    assert value("pbs_pbs_ds_tank_free") == "1496.0"
    assert value("pbs_pbs_job_verify_v-weekly", "binary_sensor") == "OFF"
    attrs = json.loads(r["homeassistant/sensor/proxmox2mqtt/guest_103_fs_fullest/config"])
    assert render(attrs["json_attributes_template"], r[attrs["state_topic"]]).startswith("{")
    assert "cipassword" not in json.dumps(r)
    assert "homeassistant/sensor/proxmox2mqtt/guest_220_fs_fullest/config" not in r  # containers: no agent
