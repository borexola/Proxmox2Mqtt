from __future__ import annotations

import json
import os
from pathlib import Path

from proxmox2mqtt.events import Detector, Limits
from proxmox2mqtt.proxmox import Collector
from proxmox2mqtt.sensors import HostSensors
from proxmox2mqtt.sinks.mqtt import MqttSink

from .fakes import FakeApi
from .test_monitor import Broker, cfg, render

ATA_SMART = {
    "health": "PASSED",
    "type": "ata",
    "attributes": [
        {"id": "  5", "name": "Reallocated_Sector_Ct", "raw": "8"},
        {"id": "  9", "name": "Power_On_Hours", "raw": "51234"},
        {"id": "190", "name": "Airflow_Temperature_Cel", "raw": "36"},
        {"id": "194", "name": "Temperature_Celsius", "raw": "38 (0 15 0 0 0)"},
        {"id": "197", "name": "Current_Pending_Sector", "raw": "0"},
        {"id": "198", "name": "Offline_Uncorrectable", "raw": "0"},
    ],
}
NVME_SMART = {
    "health": "PASSED",
    "type": "text",
    "text": "SMART/Health Information (NVMe Log 0x02)\nCritical Warning:                   0x00\n"
    "Temperature:                        41 Celsius\nAvailable Spare:                    100%\n"
    "Percentage Used:                    4%\nPower On Hours:                     12,345\n"
    "Media and Data Integrity Errors:    0\n",
}


def write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text + "\n")


def fake_sys(tmp_path: Path) -> Path:
    root = tmp_path / "sys"
    devices = root / "devices"
    # coretemp
    write(root, "class/hwmon/hwmon1/name", "coretemp")
    for i, (label, mc) in enumerate([("Package id 0", 52000), ("Core 0", 48000), ("Core 8", 55000)], start=1):
        write(root, f"class/hwmon/hwmon1/temp{i}_label", label)
        write(root, f"class/hwmon/hwmon1/temp{i}_input", str(mc))
    # nvme with its device link
    write(devices, "nvme0/model", "KINGSTON SNV2S2000G")
    write(root, "class/hwmon/hwmon2/name", "nvme")
    write(root, "class/hwmon/hwmon2/temp1_label", "Composite")
    write(root, "class/hwmon/hwmon2/temp1_input", "39850")
    write(root, "class/hwmon/hwmon2/temp2_label", "Sensor 1")
    write(root, "class/hwmon/hwmon2/temp2_input", "45850")
    os.symlink(devices / "nvme0", root / "class/hwmon/hwmon2/device")
    # board chip: one real temp, one junk, one fan, one empty fan header
    write(devices, "nct6775.656/x", "")
    write(root, "class/hwmon/hwmon3/name", "nct6798")
    write(root, "class/hwmon/hwmon3/temp1_label", "SYSTIN")
    write(root, "class/hwmon/hwmon3/temp1_input", "33000")
    write(root, "class/hwmon/hwmon3/temp2_input", "-62000")
    write(root, "class/hwmon/hwmon3/fan2_input", "812")
    write(root, "class/hwmon/hwmon3/fan3_input", "0")
    os.symlink(devices / "nct6775.656", root / "class/hwmon/hwmon3/device")
    # RAPL
    write(root, "class/powercap/intel-rapl:0/name", "package-0")
    write(root, "class/powercap/intel-rapl:0/energy_uj", "1000000")
    write(root, "class/powercap/intel-rapl:0/max_energy_range_uj", "262143328850")
    # Intel iGPU on i915
    write(devices, "pci0000:00/0000:00:02.0/x", "")
    write(devices, "drivers/i915/x", "")
    os.symlink(devices / "drivers/i915", devices / "pci0000:00/0000:00:02.0/driver")
    (root / "class/drm/card0").mkdir(parents=True)
    os.symlink(devices / "pci0000:00/0000:00:02.0", root / "class/drm/card0/device")
    write(root, "class/drm/card0/gt/gt0/rps_act_freq_mhz", "1200")
    write(root, "class/drm/card0/gt/gt0/rc6_residency_ms", "100000")
    return root


def test_host_sensors(tmp_path):
    root = fake_sys(tmp_path)
    hs = HostSensors(str(root))
    assert hs.available()
    first = {r.key: r for r in hs.read(now=100.0)}
    assert first["cpu_package"].value == 52.0
    assert first["cpu_core_max"].value == 55.0 and first["cpu_core_avg"].value == 51.5
    nvme = first["nvme_kingston_snv2s2000g_nvme0"]
    assert (nvme.value, nvme.name) == (39.9, "NVMe KINGSTON SNV2S2000G (nvme0) temperature")
    assert first["temp_nct6798_nct6775_656_1"].value == 33.0
    assert first["temp_nct6798_nct6775_656_1"].name == "Board SYSTIN temperature"
    assert first["fan_nct6798_nct6775_656_2"].name == "Board Fan 2"
    assert "temp_nct6798_nct6775_656_2" not in first  # -62 °C: nothing connected
    assert first["fan_nct6798_nct6775_656_2"].value == 812
    assert "fan_nct6798_nct6775_656_3" not in first
    assert first["igpu_frequency"].value == 1200
    assert "cpu_power" not in first and "igpu_busy" not in first  # rates need two reads

    write(root, "class/powercap/intel-rapl:0/energy_uj", str(1_000_000 + 2 * 35_000_000))  # 35 W over 2 s
    write(root, "class/drm/card0/gt/gt0/rc6_residency_ms", str(100_000 + 1500))  # idle 1.5 s of 2 s
    write(root, "class/hwmon/hwmon3/fan2_input", "0")
    second = {r.key: r for r in hs.read(now=102.0)}
    assert second["cpu_power"].value == 35.0
    assert second["igpu_busy"].value == 25.0
    assert second["fan_nct6798_nct6775_656_2"].value == 0  # a fan that stopped is still shown

    # RAPL counter wrap
    write(root, "class/powercap/intel-rapl:0/energy_uj", "500000")
    assert {r.key: r for r in hs.read(now=104.0)}["cpu_power"].value > 0


def test_host_sensors_unreadable_root(tmp_path):
    hs = HostSensors(str(tmp_path / "nothing"))
    assert not hs.available() and hs.read() == []


async def test_smart_details_and_events(tmp_path):
    api = FakeApi()
    api.data["/nodes/pve/disks/smart?disk=%2Fdev%2Fsdb"] = ATA_SMART
    api.data["/nodes/pve/disks/smart?disk=%2Fdev%2Fnvme0n1"] = NVME_SMART
    api.data["/nodes/pve/apt/update"] = [{"Package": "pve-manager"}, {"Package": "libc6"}]
    api.data["/nodes/pve/rrddata?timeframe=hour&cf=AVERAGE"] = [{"time": 1, "netin": 1500.5, "netout": 300.0}, {"time": 2}]
    col = Collector(cfg(), api, HostSensors(str(fake_sys(tmp_path))))
    det = Detector(limits=Limits(99.0, disk_temp_warn=40.0, cpu_temp_warn=90.0, ssd_temp_warn=40.0))
    snap = await col.read(now=0.0)
    hdd, nvme = snap.disks["pve_SN0000002"], snap.disks["pve_SN0000001"]
    assert (hdd.temperature, hdd.power_on_hours, hdd.reallocated, hdd.pending) == (38.0, 51234, 8, 0)
    assert (nvme.temperature, nvme.power_on_hours, nvme.percent_used, nvme.media_errors, nvme.available_spare) == (41.0, 12345, 4, 0, 100)
    n = snap.nodes["pve"]
    assert (n.updates, n.net_in_rate, n.net_out_rate) == (2, 1500.5, 300.0)
    assert any(r.key == "cpu_package" for r in n.sensors)

    ev = {(e.event_type, e.object) for e in det.update(snap)}
    assert ("temperature_high", "disk/pve/SN0000001") in ev  # 41 °C >= 40
    assert ("disk_sectors", "disk/pve/SN0000002") in ev  # 8 reallocated at start

    smart = api.data["/nodes/pve/disks/smart?disk=%2Fdev%2Fsdb"]
    smart["attributes"][4]["raw"] = "3"  # pending 0 -> 3
    api.data["/nodes/pve/disks/smart?disk=%2Fdev%2Fnvme0n1"]["text"] = NVME_SMART["text"].replace("41 Celsius", "30 Celsius")
    col._disks_at = -10_000
    events = det.update(await col.read(now=30.0))
    by = {(e.event_type, e.object): e for e in events}
    assert by[("disk_sectors", "disk/pve/SN0000002")].severity == "critical"
    assert by[("disk_sectors", "disk/pve/SN0000002")].message.endswith("pending 0 -> 3")
    assert ("temperature_ok", "disk/pve/SN0000001") in by

    # MQTT: disk devices and host sensors in Home Assistant
    sink, broker = MqttSink(cfg()), Broker()
    sink.update(col_snap := await col.read(now=60.0), True)
    await sink.sync(broker.publish)
    r = broker.retained
    conf = json.loads(r["homeassistant/sensor/proxmox2mqtt/disk_pve_SN0000002_temperature/config"])
    assert conf["device"]["name"] == "Disk sdb ST4000DM000-1F2168" and conf["device"]["via_device"] == "proxmox2mqtt_node_pve"
    assert render(conf["value_template"], r[conf["state_topic"]]) == "38.0"
    assert "homeassistant/sensor/proxmox2mqtt/disk_pve_SN0000002_media_errors/config" not in r  # ATA disk
    conf = json.loads(r["homeassistant/sensor/proxmox2mqtt/node_pve_hw_cpu_package/config"])
    assert conf["device_class"] == "temperature" and conf["unit_of_measurement"] == "°C"
    assert render(conf["value_template"], r[conf["state_topic"]]) == "52.0"
    conf = json.loads(r["homeassistant/sensor/proxmox2mqtt/node_pve_hw_igpu_busy/config"])
    assert render(conf["value_template"], r[conf["state_topic"]]) == "100.0"  # rc6 counter did not move
    conf = json.loads(r["homeassistant/sensor/proxmox2mqtt/node_pve_updates/config"])
    assert render(conf["value_template"], r[conf["state_topic"]]) == "2"
    conf = json.loads(r["homeassistant/sensor/proxmox2mqtt/node_pve_net_in_rate/config"])
    assert render(conf["value_template"], r[conf["state_topic"]]) == "1.5"
    assert col_snap.nodes["pve"].sensors


def test_real_sysfs_does_not_crash():
    """On whatever machine runs the tests: reading must never raise."""
    hs = HostSensors()
    hs.read(now=1.0)
    for r in hs.read(now=3.0):
        assert r.key and r.name and (r.unit or r.kind in ("count", "gauge"))  # counters have no unit


def test_ssds_have_their_own_temperature_limit():
    from proxmox2mqtt.model import Disk, Snapshot
    snap = Snapshot(time=0.0)
    snap.disks = {"n": Disk(node="pve", devpath="/dev/nvme1n1", model="NVMe", serial="SN1", kind="nvme", temperature=57.0),
                  "h": Disk(node="pve", devpath="/dev/sda", model="HDD", serial="SN2", kind="hdd", temperature=57.0)}
    ev = {e.object for e in Detector().update(snap) if e.event_type == "temperature_high"}
    assert ev == {"disk/pve/SN2"}  # 57 °C: normal for an NVMe drive (limit 70), hot for a hard drive (limit 55)
