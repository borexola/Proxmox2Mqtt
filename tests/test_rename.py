"""Moving over from the old name: the old retained MQTT topics are removed once."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from proxmox2mqtt.sinks.mqtt import OLD_PREFIX, MqttSink

from .test_monitor import cfg


class FakeClient:
    def __init__(self, retained: dict[str, str]) -> None:
        self.retained = retained
        self.subs: list[str] = []
        self.queue: asyncio.Queue = asyncio.Queue()

    async def subscribe(self, sub):
        self.subs.append(sub)
        head = sub.split("#")[0].split("+")[0]
        for topic, payload in self.retained.items():
            parts, want = topic.split("/"), sub.split("/")
            if sub.endswith("#") and topic.startswith(head) or (len(parts) == len(want) and all(w in ("+", p) for w, p in zip(want, parts, strict=True))):
                await self.queue.put(SimpleNamespace(topic=topic, payload=payload.encode(), retain=True))

    async def unsubscribe(self, sub):
        self.subs.remove(sub)

    async def publish(self, topic, payload, qos=0, retain=False):
        if retain and payload == "":
            self.retained.pop(topic, None)

    @property
    def messages(self):
        async def gen():
            while True:
                yield await self.queue.get()
        return gen()


async def test_old_topics_are_cleared_once(tmp_path):
    old = OLD_PREFIX
    retained = {f"{old}/status": "online", f"{old}/node/pve": "{}", f"homeassistant/sensor/{old}/node_pve_cpu/config": "{}",
                "homeassistant/sensor/other_app/x/config": "{}", "proxmox2mqtt/status": "online"}
    client = FakeClient(retained)
    sink = MqttSink(cfg())
    marker = tmp_path / ".clear-old-mqtt"
    await sink._clear_old_name(client, marker)  # no marker: nothing happens
    assert len(retained) == 5
    marker.touch()
    await sink._clear_old_name(client, marker)
    assert set(retained) == {"homeassistant/sensor/other_app/x/config", "proxmox2mqtt/status"}
    assert not marker.exists() and not client.subs
