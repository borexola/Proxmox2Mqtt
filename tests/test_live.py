"""The quick "live" reads between full ones: web page only, the full read is never changed."""

from __future__ import annotations

import asyncio
import json
import time

from proxmox2mqtt import app
from proxmox2mqtt.model import Snapshot
from proxmox2mqtt.proxmox import Collector
from proxmox2mqtt.sensors import HostSensors
from proxmox2mqtt.sinks.web import WebSink

from .fakes import FakeApi
from .test_monitor import cfg


def net_card(root, name, rx, tx):
    stats = root / "class/net" / name / "statistics"
    stats.mkdir(parents=True, exist_ok=True)
    (stats / "rx_bytes").write_text(f"{rx}\n")
    (stats / "tx_bytes").write_text(f"{tx}\n")


def test_read_net(tmp_path):
    sensors = HostSensors(str(tmp_path))
    net_card(tmp_path, "enp3s0", 1000, 500)
    assert sensors.read_net(["enp3s0"], now=10.0) is None  # the first read only sets the counters
    net_card(tmp_path, "enp3s0", 3000, 1500)
    assert sensors.read_net(["enp3s0"], now=12.0) == (1000.0, 500.0)
    assert sensors.read_net(["enp3s0", "missing"], now=14.0) is None
    assert sensors.read_net([], now=14.0) is None


async def test_live_read_leaves_the_full_read_alone():
    api = FakeApi()
    collector = Collector(cfg(), api)
    full = await collector.read(now=1.0)
    api.data["/nodes/pve/status"]["cpu"] = 0.5
    api.data["/nodes/pve/status"]["memory"]["used"] = 40 * 2**30
    live = await collector.read_live(full, now=3.0)
    assert live.nodes["pve"].cpu == 50.0 and live.time == 3.0
    assert full.nodes["pve"].cpu != 50.0 and full.time == 1.0
    assert list(live.guests) == list(full.guests)


async def test_host_network_only_on_the_host(tmp_path):
    """In a container /sys/class/net is the container's own network: the bridge vmbr0 is missing there."""
    api = FakeApi()
    sensors = HostSensors(str(tmp_path))
    collector = Collector(cfg(), api, sensors)
    collector._sensor_node = lambda snap: snap.nodes["pve"]
    net_card(tmp_path, "enp3s0", 1000, 1000)
    full = await collector.read(now=1.0)
    rrd = full.nodes["pve"].net_in_rate
    net_card(tmp_path, "enp3s0", 9000, 9000)
    live = await collector.read_live(full, now=3.0)
    assert live.nodes["pve"].net_in_rate == rrd  # no vmbr0 here: the Proxmox figure stays
    (tmp_path / "class/net/vmbr0").mkdir()
    await collector.read_live(full)
    net_card(tmp_path, "enp3s0", 19000, 9000)
    live = await collector.read_live(full)
    assert live.nodes["pve"].net_in_rate > 0 and live.nodes["pve"].net_out_rate == 0.0


class LiveSink:
    def __init__(self) -> None:
        self.live_snaps: list[Snapshot] = []

    def live(self, snap: Snapshot) -> None:
        self.live_snaps.append(snap)


class QuickMonitor:
    async def live(self, snap: Snapshot) -> Snapshot:
        return Snapshot(time=time.time())


async def test_live_reads_stop_before_the_next_full_read():
    sink = LiveSink()
    started = time.monotonic()
    await app._live_reads(cfg(poll=1.0, live_poll=0.1), QuickMonitor(), Snapshot(time=0), [sink], asyncio.Event(), started + 0.6)
    assert 3 <= len(sink.live_snaps) <= 6
    assert time.monotonic() - started < 0.6


async def test_web_takes_live_reads_only_while_the_api_answers():
    sink = WebSink(cfg())
    full, live = Snapshot(time=1.0), Snapshot(time=2.0)
    sink.live(live)
    assert sink.snapshot is None  # no good full read yet
    sink.update(full, True)
    sink.live(live)
    assert sink.snapshot is live
    sink.update(None, False)
    sink.live(Snapshot(time=3.0))
    assert sink.snapshot is live
    assert json.loads(sink.state_bytes())["live_poll"] == 2.0
    assert json.loads(WebSink(cfg(live_poll=0)).state_bytes())["live_poll"] is None
