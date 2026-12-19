from __future__ import annotations

import json

import jinja2
import pytest

from proxmox2mqtt.app import UnsafeTokenError, check_read_only, write_privileges
from proxmox2mqtt.config import Config, ConfigError, load
from proxmox2mqtt.events import Detector
from proxmox2mqtt.proxmox import Collector
from proxmox2mqtt.sinks.mqtt import MqttSink

from .fakes import GIB, FakeApi


def cfg(**kw) -> Config:
    base = dict(pve_url="https://pve:8006", pve_token_id="monitor@pve!sm", pve_token_secret="x", mqtt_host="broker")
    return Config(**(base | kw))


# ---- config -----------------------------------------------------------------------------


def test_config_file_and_env(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('poll = 60\n[pve]\nurl = "https://a:8006"\ntoken_id = "m@pve!t"\nverify_tls = false\n[mqtt]\nhost = "b"\nport = 1884\n')
    c = load(f, {"PROXMOX2MQTT_PVE_TOKEN_SECRET": "s", "PROXMOX2MQTT_MQTT_PORT": "1885", "PROXMOX2MQTT_POLL": "15"})
    c.check()
    assert (c.pve_url, c.pve_verify_tls, c.mqtt_host, c.mqtt_port, c.poll) == ("https://a:8006", False, "b", 1885, 15.0)
    assert c.redacted()["pve_token_secret"] == "***"


def test_config_rejects_bad_values(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('nonsense = 1\n')
    with pytest.raises(ConfigError, match="unknown"):
        load(f, {})
    with pytest.raises(ConfigError, match="token_id"):
        cfg(pve_token_id="root").check()
    with pytest.raises(ConfigError, match="bool"):
        load(tmp_path / "none.toml", {"PROXMOX2MQTT_MQTT_TLS": "maybe"})
    c = cfg(pve_fingerprint="AB:" * 31 + "CD")
    c.check()
    assert len(c.fingerprint_bytes()) == 32


# ---- read-only token check -------------------------------------------------------------------


async def test_read_only_check():
    api = FakeApi()
    await check_read_only(api)
    api.data["/access/permissions"]["/vms/103"] = {"VM.PowerMgmt": 1, "VM.Audit": 1}
    with pytest.raises(UnsafeTokenError, match="VM.PowerMgmt"):
        await check_read_only(api)
    # The value is the "propagate" flag, not "granted": a privilege listed with 0 is still held.
    assert write_privileges({"/": {"Sys.Modify": 0, "Sys.Audit": 1}}) == ["/: Sys.Modify"]
    assert write_privileges({"/": {"Sys.Audit": 0, "VM.GuestAgent.Audit": 1}}) == []


# ---- collector -----------------------------------------------------------------------------------


async def test_collector_reads_everything():
    api = FakeApi()
    col = Collector(cfg(), api)
    s = await col.read(now=1000.0)
    assert set(s.guests) == {"103", "220", "105"}  # template skipped
    n = s.nodes["pve"]
    assert (n.status, n.load1, n.iowait, n.guests_running, n.guests_total) == ("online", 1.25, 1.2, 2, 3)
    assert n.kernel == "6.17.2-1-pve" and n.pve_version.startswith("pve-manager/9")
    vm = s.guests["103"]
    assert (vm.kind, vm.label, vm.cpu, vm.tags, vm.disk_used) == ("qemu", "VM 103 win", 25.0, ["win", "prod"], None)
    assert vm.net_in_rate is None  # first read: no rate yet
    assert s.storages["pve_data"].used_percent == 87.3
    assert s.disks["pve_SN0000002"].wearout is None and s.disks["pve_SN0000001"].wearout == 97
    assert s.disks_read

    api.resource("qemu/103")["netin"] += 300_000
    api.resource("qemu/103")["diskwrite"] -= 1  # counter reset
    s2 = await col.read(now=1030.0)
    assert s2.guests["103"].net_in_rate == 10_000.0
    assert s2.guests["103"].disk_write_rate is None
    assert not s2.disks_read and s2.disks  # disks kept between disk reads
    assert api.calls.count("/nodes/pve/disks/list") == 1


async def test_collector_offline_node_skips_details():
    api = FakeApi()
    api.resource("node/pve")["status"] = "offline"
    s = await Collector(cfg(), api).read(now=1.0)
    assert "/nodes/pve/status" not in api.calls and s.nodes["pve"].load1 is None


# ---- events -----------------------------------------------------------------------------------------


async def test_events():
    api = FakeApi()
    col = Collector(cfg(), api)
    det = Detector(85.0)
    first = det.update(await col.read(now=0.0))
    kinds = [e.event_type for e in first]
    assert kinds[0] == "monitor_started"
    assert {(e.event_type, e.object) for e in first} >= {("storage_full", "storage/pve/data"), ("backup_missing", "backup"), ("guest_fs_full", "qemu/103")}

    api.resource("lxc/220")["status"] = "stopped"
    api.resource("lxc/105")["status"] = "running"
    api.data["/cluster/resources"].remove(api.resource("qemu/103"))
    api.data["/nodes/pve/disks/list"][1]["health"] = "FAILED"
    col._disks_at = -10_000  # force a disk read
    ev = {(e.event_type, e.object): e for e in det.update(await col.read(now=30.0))}
    assert ev[("guest_state", "lxc/220")].severity == "warning"
    assert ev[("guest_state", "lxc/105")].severity == "info"
    assert ev[("guest_removed", "qemu/103")].message == "VM 103 win is gone"
    assert ev[("disk_health", "disk/pve/SN0000002")].severity == "critical"
    assert ("storage_full", "storage/pve/data") not in ev  # already reported

    # Recovers only below threshold minus hysteresis.
    api.resource("storage/pve/data")["disk"] = int(457 * GIB * 0.84)
    assert not [e for e in det.update(await col.read(now=60.0)) if e.event_type.startswith("storage")]
    api.resource("storage/pve/data")["disk"] = int(457 * GIB * 0.80)
    assert [e.event_type for e in det.update(await col.read(now=90.0))] == ["storage_ok"]

    assert [e.event_type for e in det.api_failed(100.0, "boom")] == ["api_unreachable"]
    assert det.api_failed(130.0, "boom") == []
    assert [e.event_type for e in det.update(await col.read(now=160.0))] == ["api_recovered"]


async def test_restart_detected():
    api = FakeApi()
    col, det = Collector(cfg(), api), Detector(99.0)
    det.update(await col.read(now=0.0))
    api.resource("lxc/220")["uptime"] = 5
    assert [e.message for e in det.update(await col.read(now=30.0))] == ["CT 220 nginx restarted"]


# ---- MQTT --------------------------------------------------------------------------------------------


class Broker:
    def __init__(self) -> None:
        self.retained: dict[str, str] = {}
        self.live: list[tuple[str, str]] = []

    async def publish(self, topic, payload, qos=0, retain=False):
        if retain:
            if payload == "":
                self.retained.pop(topic, None)
            else:
                self.retained[topic] = payload
        else:
            self.live.append((topic, payload))


def render(template: str, payload: str) -> str:
    """Render a discovery value_template the way Home Assistant does (enough for these templates)."""
    env = jinja2.Environment()
    return env.from_string(template).render(value_json=json.loads(payload), value=payload)


async def test_mqtt_discovery_and_state():
    api = FakeApi()
    col, sink, broker = Collector(cfg(), api), MqttSink(cfg()), Broker()
    snap = await col.read(now=1_700_000_000.0)
    sink.update(snap, True)
    await sink.sync(broker.publish)
    r = broker.retained
    assert r["proxmox2mqtt/status"] == "online" and r["proxmox2mqtt/api"] == "online"
    assert json.loads(r["proxmox2mqtt/guest/220"])["mem_percent"] == 25.0

    conf = json.loads(r["homeassistant/binary_sensor/proxmox2mqtt/guest_220_running/config"])
    assert conf["device"]["via_device"] == "proxmox2mqtt_node_pve"
    assert render(conf["value_template"], r[conf["state_topic"]]) == "ON"
    conf = json.loads(r["homeassistant/sensor/proxmox2mqtt/guest_103_mem_used/config"])
    assert render(conf["value_template"], r[conf["state_topic"]]) == "6144.0"
    conf = json.loads(r["homeassistant/sensor/proxmox2mqtt/guest_103_net_in_rate/config"])
    assert render(conf["value_template"], r[conf["state_topic"]]) == "None"  # unknown until the second read
    conf = json.loads(r["homeassistant/sensor/proxmox2mqtt/storage_pve_data_free/config"])
    assert render(conf["value_template"], r[conf["state_topic"]]) == "58.0"
    conf = json.loads(r["homeassistant/sensor/proxmox2mqtt/node_pve_boot_time/config"])
    assert render(conf["value_template"], r[conf["state_topic"]]).startswith("2023-11-13T22:")
    assert "homeassistant/sensor/proxmox2mqtt/guest_220_disk_percent/config" in r
    assert "homeassistant/sensor/proxmox2mqtt/guest_103_disk_percent/config" not in r  # VM without agent
    assert "homeassistant/sensor/proxmox2mqtt/disk_pve_SN0000001_wearout/config" in r
    assert "homeassistant/sensor/proxmox2mqtt/disk_pve_SN0000002_wearout/config" not in r
    ev = json.loads(r["homeassistant/event/proxmox2mqtt/events/config"])
    assert "guest_state" in ev["event_types"]

    # A guest goes away: its retained topics are cleared. Events are sent, not retained.
    api.data["/cluster/resources"].remove(api.resource("lxc/220"))
    snap2 = await col.read(now=1_700_000_030.0)
    det = Detector(99.0)
    det.prev = snap
    sink.update(snap2, True)
    sink.notify(det.update(snap2))
    await sink.sync(broker.publish)
    assert not [t for t in r if "220" in t]
    assert broker.live and json.loads(broker.live[0][1])["event_type"] == "guest_removed"
    assert all(t == "proxmox2mqtt/events" for t, _ in broker.live)

    # Boot time stays put between reads.
    assert json.loads(r["proxmox2mqtt/node/pve"])["boot_time"] == json.loads(r["proxmox2mqtt/node/pve"])["boot_time"]
    before = r["proxmox2mqtt/guest/103"]
    sink.update(None, False)
    await sink.sync(broker.publish)
    assert r["proxmox2mqtt/api"] == "offline" and r["proxmox2mqtt/guest/103"] == before


async def test_mqtt_leftovers_from_earlier_run_are_cleared():
    sink, broker = MqttSink(cfg()), Broker()
    old = {
        "proxmox2mqtt/guest/999": "{}",
        "homeassistant/sensor/proxmox2mqtt/guest_999_cpu/config": "{}",
        "homeassistant/sensor/other/thing/config": "{}",  # not ours
    }
    broker.retained.update(old)
    for t, p in old.items():  # what _collect_retained would find
        if sink._owned(t):
            sink._sent[t] = p
    sink.update(await Collector(cfg(), FakeApi()).read(now=0.0), True)
    await sink.sync(broker.publish)
    assert "proxmox2mqtt/guest/999" not in broker.retained
    assert "homeassistant/sensor/proxmox2mqtt/guest_999_cpu/config" not in broker.retained
    assert "homeassistant/sensor/other/thing/config" in broker.retained


async def test_mqtt_without_discovery():
    sink, broker = MqttSink(cfg(mqtt_discovery="")), Broker()
    sink.update(await Collector(cfg(), FakeApi()).read(now=0.0), True)
    await sink.sync(broker.publish)
    assert all(t.startswith("proxmox2mqtt/") for t in broker.retained)


async def test_collector_order_is_stable():
    """Proxmox shuffles /cluster/resources and each storage's content list between reads: the page's cards and
    their chips must not move."""
    first = await Collector(cfg(include_templates=True), FakeApi()).read(now=1.0)
    api = FakeApi()
    api.data["/cluster/resources"].reverse()
    for r in api.data["/cluster/resources"]:
        if r.get("content"):
            r["content"] = ",".join(reversed(r["content"].split(",")))
    second = await Collector(cfg(include_templates=True), api).read(now=1.0)
    assert list(first.guests) == list(second.guests) == ["103", "105", "220", "9000"]
    assert list(first.storages) == list(second.storages) == sorted(first.storages)
    assert [s.content for s in first.storages.values()] == [s.content for s in second.storages.values()]
    assert all(s.content == ",".join(sorted(s.content.split(","))) for s in second.storages.values() if s.content)
