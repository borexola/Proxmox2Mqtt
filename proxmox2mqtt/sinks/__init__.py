"""Where status and notifications go. MQTT now; webhooks and others plug in the same way.

A sink gets two things from the monitor:
  update(snapshot, api_ok)  the full current state, after every read (and api_ok=False when a read failed)
  notify(events)            what changed that a person should hear about
and runs its own connection loop in run(), which must never return while the monitor runs.
Sinks only send: none of them accepts commands, so nothing can reach Proxmox through them.
"""

from __future__ import annotations

from typing import Protocol

from ..events import Event
from ..model import Snapshot


class Sink(Protocol):
    name: str

    async def run(self) -> None: ...

    def update(self, snapshot: Snapshot | None, api_ok: bool) -> None: ...

    def notify(self, events: list[Event]) -> None: ...
