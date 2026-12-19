"""Host sensors added in review (PCIe errors, software RAID, power supplies, chip limits, AMD CPUs, CPUs
hidden by lxcfs) with their notifications, and a check of every Home Assistant discovery message."""

from __future__ import annotations

import json
import os

import jinja2

from proxmox2mqtt.app import Monitor
from proxmox2mqtt.events import Detector, Limits
from proxmox2mqtt.proxmox import Collector
from proxmox2mqtt.sensors import COUNT, FAN, GAUGE, TEMPERATURE, HostSensors, Reading
from proxmox2mqtt.sinks.mqtt import MqttSink

from .fakes import NOW, FakeApi, FakePbs
from .test_monitor import Broker, cfg
from .test_sensors import ATA_SMART, NVME_SMART, fake_sys, write


def by(events):
    return {(e.event_type, e.object): e for e in events}


def test_pcie_errors_raid_power_and_chip_limits(tmp_path):
    root = fake_sys(tmp_path)
    write(root, "bus/pci/devices/0000:01:00.0/aer_dev_correctable", "RxErr 2\nBadTLP 1\nTOTAL_ERR_COR 3")
    write(root, "bus/pci/devices/0000:01:00.0/aer_dev_nonfatal", "Undefined 0\nTOTAL_ERR_NONFATAL 1")
    write(root, "bus/pci/devices/0000:01:00.0/aer_dev_fatal", "Undefined 0\nTOTAL_ERR_FATAL 0")
    write(root, "bus/pci/devices/0000:02:00.0/aer_dev_correctable", "TOTAL_ERR_COR 4")
    write(root, "bus/pci/devices/0000:00:1f.0/vendor", "0x8086")  # a device without error reporting
    write(root, "block/md0/md/degraded", "1")
    write(root, "block/md0/md/array_state", "clean")
    # A power supply that reports itself, and RAM with its own critical limit.
    write(root, "class/hwmon/hwmon5/name", "corsairpsu")
    write(root, "class/hwmon/hwmon5/power1_input", "183500000")
    write(root, "class/hwmon/hwmon5/power1_label", "power total")
    write(root, "class/hwmon/hwmon5/curr2_input", "12500")
    write(root, "class/hwmon/hwmon5/curr2_label", "curr +12v")
    write(root, "class/hwmon/hwmon5/in1_input", "12080")
    write(root, "class/hwmon/hwmon5/in1_label", "in +12v")
    write(root, "class/hwmon/hwmon6/name", "spd5118")
    write(root, "class/hwmon/hwmon6/temp1_input", "78500")
    write(root, "class/hwmon/hwmon6/temp1_crit", "85000")
    write(root, "class/hwmon/hwmon3/temp1_crit", "0")  # the board chip has no limit set: not a limit
    r = {x.key: x for x in HostSensors(str(root)).read(now=1.0)}
    assert (r["pci_errors_corrected"].value, r["pci_errors_uncorrected"].value, r["pci_errors_corrected"].kind) == (7, 1, COUNT)
    assert (r["raid_md0_degraded"].value, r["raid_md0_degraded"].kind, r["raid_md0_degraded"].unit) == (1, GAUGE, None)
    assert (r["power_corsairpsu_1"].value, r["power_corsairpsu_1"].unit, r["power_corsairpsu_1"].name) == (183.5, "W", "corsairpsu power total")
    assert (r["curr_corsairpsu_2"].value, r["curr_corsairpsu_2"].unit) == (12.5, "A")
    assert r["volt_corsairpsu_1"].value == 12.08
    assert r["temp_spd5118_1"].limit == 85.0 and r["temp_nct6798_nct6775_656_1"].limit is None


def test_amd_cpu_temperature_and_cpus_hidden_by_lxcfs(tmp_path):
    root = tmp_path / "sys"
    write(root, "class/hwmon/hwmon0/name", "k10temp")
    write(root, "class/hwmon/hwmon0/temp1_label", "Tctl")
    write(root, "class/hwmon/hwmon0/temp1_input", "71500")
    write(root, "class/hwmon/hwmon0/temp3_label", "Tccd1")
    write(root, "class/hwmon/hwmon0/temp3_input", "60000")
    # In a container lxcfs lists only the CPUs the container may use (here: cpu1), but every file is still there.
    for i, khz in enumerate([1_000_000, 2_000_000, 3_000_000, 4_000_000]):
        (root / "hidden" / f"cpu{i}").mkdir(parents=True)
        write(root, f"hidden/cpu{i}/thermal_throttle/core_throttle_count", "2")
        write(root, f"hidden/cpu{i}/thermal_throttle/package_throttle_count", "5")
        write(root, f"hidden/cpu{i}/cpufreq/scaling_cur_freq", str(khz))
        (root / "bus/cpu/devices").mkdir(parents=True, exist_ok=True)
        os.symlink(root / "hidden" / f"cpu{i}", root / "bus/cpu/devices" / f"cpu{i}")
    (root / "devices/system/cpu").mkdir(parents=True)
    os.symlink(root / "hidden/cpu1", root / "devices/system/cpu/cpu1")
    hs = HostSensors(str(root))
    assert [p.name for p in hs._cpu_dirs()] == ["cpu0", "cpu1", "cpu2", "cpu3"]  # all four are known from bus/cpu
    r = {x.key: x for x in hs.read(now=1.0)}
    assert r["cpu_package"].value == 71.5 and r["cpu_package"].name == "CPU package temperature"
    # In this fake the unlisted CPUs cannot be opened either (through lxcfs they can): they are skipped without error.
    assert r["cpu_freq_avg"].value == 2000 and r["cpu_throttle_core"].value == 2
    # With cpufreq policies (not filtered by lxcfs) every core counts.
    for i, khz in enumerate([1_000_000, 2_000_000, 3_000_000, 4_000_000]):
        write(root, f"devices/system/cpu/cpufreq/policy{i}/scaling_cur_freq", str(khz))
    r = {x.key: x for x in hs.read(now=2.0)}
    assert (r["cpu_freq_avg"].value, r["cpu_freq_max"].value) == (2500, 4000)


async def test_events_from_fans_raid_pcie_and_chip_limits():
    api = FakeApi()
    col = Collector(cfg(), api)

    async def snap(now, *readings):
        s = await col.read(now=now)
        s.nodes["pve"].sensors = list(readings)
        return s

    det = Detector(limits=Limits(storage_warn_percent=99))
    first = by(det.update(await snap(NOW, Reading("fan_1", "Board CPU Fan", FAN, 900), Reading("raid_md0_degraded", "RAID md0 missing disks", GAUGE, 0),
                                     Reading("pci_errors_uncorrected", "PCIe uncorrected errors", COUNT, 0),
                                     Reading("temp_ram_1", "RAM 1-0050 temperature", TEMPERATURE, 60.0, 85.0))))
    assert not [k for k in first if k[0] in ("fan_stopped", "raid_degraded", "hardware_errors", "temperature_high")]
    ev = det.update(await snap(NOW + 30, Reading("fan_1", "Board CPU Fan", FAN, 0), Reading("raid_md0_degraded", "RAID md0 missing disks", GAUGE, 1),
                               Reading("pci_errors_uncorrected", "PCIe uncorrected errors", COUNT, 2),
                               Reading("temp_ram_1", "RAM 1-0050 temperature", TEMPERATURE, 76.0, 85.0)))
    assert {(e.event_type, e.severity, e.message) for e in ev} == {
        ("fan_stopped", "warning", "Board CPU Fan on pve has stopped (it was at 900 rpm)"),
        ("raid_degraded", "critical", "pve: RAID md0 missing disks 0 -> 1"),
        ("hardware_errors", "critical", "pve: 2 new uncorrected PCIe errors (the monitor's log names the device)"),
        ("temperature_high", "warning", "RAM 1-0050 of pve is at 76 °C (its limit is 85 °C)"),
    }
    # Nothing is repeated while it stays that way; recovery is said once.
    same = (Reading("fan_1", "Board CPU Fan", FAN, 0), Reading("raid_md0_degraded", "RAID md0 missing disks", GAUGE, 1),
            Reading("pci_errors_uncorrected", "PCIe uncorrected errors", COUNT, 2), Reading("temp_ram_1", "RAM 1-0050 temperature", TEMPERATURE, 77.0, 85.0))
    assert det.update(await snap(NOW + 60, *same)) == []
    ev = det.update(await snap(NOW + 90, Reading("fan_1", "Board CPU Fan", FAN, 850), Reading("raid_md0_degraded", "RAID md0 missing disks", GAUGE, 0),
                               Reading("pci_errors_uncorrected", "PCIe uncorrected errors", COUNT, 2),
                               Reading("temp_ram_1", "RAM 1-0050 temperature", TEMPERATURE, 60.0, 85.0)))
    assert [(e.event_type, e.severity) for e in ev] == [("fan_stopped", "info"), ("raid_degraded", "info"), ("temperature_ok", "info")]
    assert ev[1].message == "pve: RAID md0 is complete again"

    # Fans that stop on purpose: switched off in the settings.
    quiet = Detector(limits=Limits(storage_warn_percent=99, fan_stop_warn=False))
    quiet.update(await snap(NOW + 120, Reading("fan_1", "Board CPU Fan", FAN, 900)))
    assert quiet.update(await snap(NOW + 150, Reading("fan_1", "Board CPU Fan", FAN, 0))) == []

    # Already wrong when the monitor starts.
    start = by(Detector(99.0).update(await snap(NOW + 180, Reading("raid_md0_degraded", "RAID md0 missing disks", GAUGE, 1),
                                                Reading("pci_errors_uncorrected", "PCIe uncorrected errors", COUNT, 4))))
    assert start[("raid_degraded", "node/pve")].severity == "critical" and start[("hardware_errors", "node/pve")].severity == "warning"


# ---- Home Assistant discovery: every message, against Home Assistant's own rules --------------------------------------

# device_class -> units Home Assistant accepts with it (homeassistant/components/sensor/const.py, DEVICE_CLASS_UNITS)
SENSOR_UNITS = {
    "temperature": {"°C"}, "power": {"W"}, "frequency": {"MHz"}, "voltage": {"V"}, "current": {"A"}, "duration": {"h"},
    "data_rate": {"kB/s"}, "data_size": {"MiB", "GiB"}, "timestamp": {None},
}
# device classes that only allow the "measurement" state class (DEVICE_CLASS_STATE_CLASSES)
MEASUREMENT_ONLY = {"temperature", "power", "frequency", "voltage", "current", "data_rate"}
BINARY_CLASSES = {"connectivity", "problem", "running"}


async def test_every_discovery_message_is_valid(tmp_path):
    api = FakeApi()
    api.data["/nodes/pve/disks/smart?disk=%2Fdev%2Fsdb"] = ATA_SMART
    api.data["/nodes/pve/disks/smart?disk=%2Fdev%2Fnvme0n1"] = NVME_SMART
    api.data["/nodes/pve/disks/zfs"] = [{"name": "tank", "health": "ONLINE", "size": 100, "alloc": 10, "frag": 3}]
    api.data["/nodes/pve/disks/zfs/tank"] = {"name": "tank", "state": "ONLINE", "errors": "No known data errors", "children": []}
    api.data["/nodes/pve/rrddata?timeframe=hour&cf=AVERAGE"] = [{"time": 1, "netin": 10, "netout": 5, "pressurecpusome": 1, "pressureiosome": 2, "pressurememorysome": 0}]
    api.data["/nodes/pve/lxc/220/status/current"] |= {"swap": 1, "maxswap": 2}
    api.data["/nodes/pve/replication"] = [{"id": "103-0", "fail_count": 2, "error": "no route"}]
    api.data["/cluster/status"].append({"type": "cluster", "name": "home", "quorate": 1})
    pbs = FakePbs()
    pbs.data["/nodes/localhost/services"] = [{"name": "proxmox-backup", "state": "running"}]
    pbs.data["/tape/backup"] = [{"id": "tape-weekly", "store": "tank", "last-run-state": "OK", "last-run-endtime": NOW - 5}]
    root = fake_sys(tmp_path)
    write(root, "block/sdb/stat", "100 0 1000 0 50 0 2000 0 0 100 0")
    write(root, "block/md0/md/degraded", "0")
    write(root, "bus/pci/devices/0000:01:00.0/aer_dev_fatal", "TOTAL_ERR_FATAL 0")
    write(root, "class/hwmon/hwmon5/name", "corsairpsu")
    write(root, "class/hwmon/hwmon5/curr2_input", "12500")
    c = cfg(pbs_url="https://pbs:8007", pbs_token_id="m@pbs!t", pbs_token_secret="s", sysfs_root=str(root), sensors="on")
    m = Monitor(c, api, pbs)
    await m.read()
    write(root, "block/sdb/stat", "200 0 3048 0 60 0 4048 0 0 600 0")
    snap = await m.read()
    sink, broker = MqttSink(c), Broker()
    sink.update(snap, True)
    await sink.sync(broker.publish)
    r = broker.retained
    env = jinja2.Environment()
    seen_ids: set[str] = set()
    checked = 0
    for topic, payload in r.items():
        if not topic.startswith("homeassistant/"):
            json.loads(payload) if payload.startswith("{") else None
            continue
        component, conf = topic.split("/")[1], json.loads(payload)
        checked += 1
        assert conf["unique_id"] not in seen_ids, topic
        seen_ids.add(conf["unique_id"])
        assert conf["device"]["identifiers"] and conf["name"] and conf["origin"]["name"] == "Proxmox2Mqtt"
        state = r[conf["state_topic"]] if conf["state_topic"] != "proxmox2mqtt/events" else None
        for a in conf.get("availability", []):
            assert a["topic"] in r, (topic, a)
            if "value_template" in a:
                assert env.from_string(a["value_template"]).render(value_json=json.loads(r[a["topic"]])) == "online"
        if "availability_topic" in conf:
            assert conf["availability_topic"] in r
        value = None
        if "value_template" in conf:
            value = env.from_string(conf["value_template"]).render(value_json=json.loads(state), value=state)
        if "json_attributes_template" in conf:
            attrs = env.from_string(conf["json_attributes_template"]).render(value_json=json.loads(r[conf["json_attributes_topic"]]))
            assert isinstance(json.loads(attrs), dict), topic
        elif "json_attributes_topic" in conf:
            assert isinstance(json.loads(r[conf["json_attributes_topic"]]), dict), topic
        dclass, unit, sclass = conf.get("device_class"), conf.get("unit_of_measurement"), conf.get("state_class")
        if component == "binary_sensor":
            assert dclass in BINARY_CLASSES and unit is None and sclass is None, topic
            assert value in ("ON", "OFF") or (value is None and conf.get("payload_on") == "online"), (topic, value)
        elif component == "sensor":
            assert sclass in (None, "measurement", "total_increasing"), topic
            if dclass is not None:
                assert unit in SENSOR_UNITS[dclass], (topic, dclass, unit)
            if dclass == "timestamp":
                assert sclass is None and unit is None, topic
                assert value == "None" or value.endswith("+00:00"), (topic, value)
            if dclass in MEASUREMENT_ONLY:
                assert sclass == "measurement", (topic, sclass)
            if sclass or unit:  # numeric: a number, or None for "unknown"
                assert value == "None" or float(value) is not None, (topic, value)
            else:
                assert value is not None and len(value) <= 255, (topic, value)
        else:
            assert component == "event" and conf["event_types"]
    assert checked > 150
    # The new entities are among them.
    for oid in ("sensor/proxmox2mqtt/node_pve_hw_pci_errors_uncorrected", "sensor/proxmox2mqtt/node_pve_hw_raid_md0_degraded",
                "sensor/proxmox2mqtt/node_pve_hw_curr_corsairpsu_2", "sensor/proxmox2mqtt/zfs_pve_tank_device_errors",
                "sensor/proxmox2mqtt/pbs_pbs_updates", "binary_sensor/proxmox2mqtt/pbs_pbs_services", "sensor/proxmox2mqtt/pbs_pbs_backup_groups",
                "binary_sensor/proxmox2mqtt/pbs_pbs_job_tape_tape-weekly", "sensor/proxmox2mqtt/replication_failures", "binary_sensor/proxmox2mqtt/quorate",
                "sensor/proxmox2mqtt/pbs_pbs_ds_tank_gc_pending"):
        assert f"homeassistant/{oid}/config" in r, oid
    conf = json.loads(r["homeassistant/sensor/proxmox2mqtt/node_pve_hw_pci_errors_uncorrected/config"])
    assert conf["state_class"] == "total_increasing" and "unit_of_measurement" not in conf
    conf = json.loads(r["homeassistant/sensor/proxmox2mqtt/node_pve_hw_raid_md0_degraded/config"])
    assert conf["state_class"] == "measurement"
    groups = json.loads(r["homeassistant/sensor/proxmox2mqtt/pbs_pbs_backup_groups/config"])
    attrs = json.loads(env.from_string(groups["json_attributes_template"]).render(value_json=json.loads(r[groups["state_topic"]])))
    assert set(attrs["newest_backup"]) == {"vm/103", "ct/220", "host/desktop"}  # host backups only PBS knows about
