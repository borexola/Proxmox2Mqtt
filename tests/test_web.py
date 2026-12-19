"""The web dashboard: pages, the state API, password, read-only, no secrets."""

from __future__ import annotations

import base64
import json

from aiohttp.test_utils import TestClient, TestServer

from proxmox2mqtt.app import Monitor
from proxmox2mqtt.events import Detector
from proxmox2mqtt.sinks.web import WebSink

from .fakes import NOW, FakeApi, FakePbs
from .test_monitor import cfg

PASSWORD = "test-password-1"
SENT_BY_PAGE = {"X-Requested-With": "proxmox2mqtt"}


def web_cfg(**kw):
    kw.setdefault("web_password", PASSWORD)
    return cfg(pbs_url="https://pbs:8007", pbs_token_id="m@pbs!t", pbs_token_secret="pbs-secret-value",
               pve_token_secret="pve-secret-value", mqtt_password="mqtt-secret-value", **kw)


async def sign_in(client, password: str = PASSWORD):
    r = await client.post("/api/login", json={"password": password}, headers=SENT_BY_PAGE)
    assert r.status == 200, await r.text()


async def filled_sink(c) -> WebSink:
    sink = WebSink(c)
    m = Monitor(c, FakeApi(), FakePbs())
    snap = await m.read()
    sink.update(snap, True)
    sink.notify(Detector().update(snap))
    return sink


def basic(user: str, password: str) -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


async def test_pages_and_state():
    c = web_cfg()
    sink = await filled_sink(c)
    async with TestClient(TestServer(sink.app())) as client:
        assert (await client.get("/api/state")).status == 401
        await sign_in(client)
        r = await client.get("/")
        assert r.status == 200 and "text/html" in r.headers["Content-Type"]
        assert "Proxmox2Mqtt" in await r.text()
        assert r.headers["X-Frame-Options"] == "DENY" and "default-src 'self'" in r.headers["Content-Security-Policy"]
        for path in ("/app.js", "/style.css", "/favicon.svg"):
            assert (await client.get(path)).status == 200
        r = await client.get("/api/state")
        state = await r.json()
        snap = state["snapshot"]
        assert state["api_ok"] is True and state["limits"]["storage_warn_percent"] == 90
        assert {g["label"] for g in snap["guests"]} == {"VM 103 win", "CT 220 nginx", "CT 105 debian"}
        vm = next(g for g in snap["guests"] if g["vmid"] == 103)
        assert vm["fs_fullest"] == {"mountpoint": "/data", "used_percent": 95.0}
        assert snap["pbs"]["datastores"]["tank"]["used_percent"] == 63.5
        assert "failed" in snap["pbs"]["jobs"]["verify_v-weekly"]
        assert state["events"] and state["events"][0]["event_type"]
        assert "history" not in state
        hist = await (await client.get("/api/history")).json()
        assert list(hist["nodes"]) == ["pve"] and len(hist["nodes"]["pve"][0]) == 7
        assert set(hist["guests"]) == {"103", "220", "105"} and len(hist["guests"]["103"][0]) == 3
        assert (await client.get("/healthz")).status == 200
        assert (await client.get("/nothing")).status == 404


async def test_read_only_and_no_secrets():
    c = web_cfg()
    sink = await filled_sink(c)
    async with TestClient(TestServer(sink.app())) as client:
        await sign_in(client)
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            assert (await client.request(method, "/api/state")).status == 403  # not sent by the page
            assert (await client.request(method, "/api/state", headers=SENT_BY_PAGE)).status == 405
        body = await (await client.get("/api/state")).text()
        body += await (await client.get("/api/settings")).text()
    for secret in ("pve-secret-value", "pbs-secret-value", "mqtt-secret-value", "cipassword", PASSWORD):
        assert secret not in body


async def test_password_and_basic_auth_for_scripts():
    c = web_cfg(web_password="pa:ss wörd")
    sink = await filled_sink(c)
    async with TestClient(TestServer(sink.app())) as client:
        r = await client.get("/api/state")
        assert r.status == 401 and r.headers["X-Login"] == "login" and "WWW-Authenticate" not in r.headers
        assert (await client.get("/")).status == 200  # the page itself is public: it shows the sign-in form
        assert (await client.get("/api/state", headers=basic("admin", "wrong"))).status == 401
        assert (await client.get("/api/state", headers=basic("other", "pa:ss wörd"))).status == 401
        assert (await client.get("/api/state", headers={"Authorization": "Basic !!!"})).status == 401
        assert (await client.get("/api/state", headers=basic("admin", "pa:ss wörd"))).status == 200
        assert (await client.get("/healthz")).status == 200  # health check needs no password
        info = await (await client.get("/api/session")).json()
        assert info["user"] is None and info["password"] and not info["setup"]


async def test_before_the_first_read_and_after_a_failed_one():
    sink = WebSink(web_cfg())
    state = json.loads(sink.state_bytes())
    assert state["snapshot"] is None and state["updated"] is None
    snap = await Monitor(web_cfg(), FakeApi(), FakePbs()).read()
    sink.update(snap, True)
    sink.update(None, False)  # a read failed: the last data stays, marked as not current
    state = json.loads(sink.state_bytes())
    assert state["api_ok"] is False and state["snapshot"]["guests"]


async def test_history_one_point_a_minute_for_a_day():
    c = web_cfg()
    sink = WebSink(c)
    snap = await Monitor(c, FakeApi(), FakePbs()).read()
    for i in range(6000):  # 50 hours, read every 30 s
        snap.time = NOW + i * 30
        sink.update(snap, True)
    points = sink.history["pve"]
    assert len(points) == 1441 and points[-1][0] - points[0][0] == 24 * 3600
    assert all(b[0] - a[0] == 60 for a, b in zip(list(points)[:-1], list(points)[1:], strict=True))
    assert len(sink.guest_history["103"]) == 361
    assert sink.guest_history["105"][-1][1:] == (None, None)  # stopped: no CPU or memory
    hist = json.loads(sink.history_bytes())
    assert hist["step"] == 60 and len(hist["nodes"]["pve"]) == 1441
