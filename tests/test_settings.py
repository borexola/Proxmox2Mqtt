"""First start (set the password with the setup code), sign-in, and the settings page."""

from __future__ import annotations

import json
import tomllib

import pytest
from aiohttp.test_utils import TestClient, TestServer

from proxmox2mqtt.config import ConfigError, load
from proxmox2mqtt.settings import EDITABLE, apply, hash_password, read_file, render, verify_password
from proxmox2mqtt.sinks.web import WebSink

from .test_monitor import cfg
from .test_web import PASSWORD, SENT_BY_PAGE, sign_in, web_cfg


def page_sink(c, tmp_path, **kw) -> tuple[WebSink, list]:
    restarts: list = []
    sink = WebSink(c, path=tmp_path / "config.toml", **kw)
    sink.restart = lambda: restarts.append(1)
    sink._restart_soon = sink.restart  # the real one waits a second so the answer reaches the page first
    return sink, restarts


async def test_first_start_needs_the_setup_code(tmp_path):
    sink, _ = page_sink(cfg(web_password=""), tmp_path)
    assert sink.needs_password() and len(sink.setup_code) == 9
    async with TestClient(TestServer(sink.app())) as client:
        r = await client.get("/api/state")
        assert r.status == 401 and r.headers["X-Login"] == "setup"
        assert (await (await client.get("/api/session")).json())["setup"] is True
        r = await client.post("/api/setup", json={"code": "WRONG-CODE", "password": "long enough"}, headers=SENT_BY_PAGE)
        assert r.status == 403 and not sink._has_password()
        r = await client.post("/api/setup", json={"code": sink.setup_code.lower(), "password": "short"}, headers=SENT_BY_PAGE)
        assert r.status == 400
        r = await client.post("/api/setup", json={"code": sink.setup_code, "password": "long enough"}, headers=SENT_BY_PAGE)
        assert r.status == 200 and sink.setup_code is None
        assert (await client.get("/api/state")).status == 200  # signed in straight away
        # Done once: no second setup.
        r = await client.post("/api/setup", json={"code": "x", "password": "another one"}, headers=SENT_BY_PAGE)
        assert r.status == 409
    stored = read_file(tmp_path / "config.toml")
    assert verify_password("long enough", stored["web_password_hash"]) and "long enough" not in (tmp_path / "config.toml").read_text()
    assert (tmp_path / "config.toml").stat().st_mode & 0o077 == 0  # new file: owner only


async def test_wrong_codes_and_passwords_are_slowed_down(tmp_path):
    sink, _ = page_sink(cfg(web_password=""), tmp_path)
    async with TestClient(TestServer(sink.app())) as client:
        for _ in range(5):
            await client.post("/api/setup", json={"code": "AAAA-AAAA", "password": "long enough"}, headers=SENT_BY_PAGE)
        r = await client.post("/api/setup", json={"code": sink.setup_code, "password": "long enough"}, headers=SENT_BY_PAGE)
        assert r.status == 429  # even the right code waits now
    sink, _ = page_sink(web_cfg(), tmp_path)
    async with TestClient(TestServer(sink.app())) as client:
        for _ in range(5):
            assert (await client.post("/api/login", json={"password": "nope"}, headers=SENT_BY_PAGE)).status == 403
        assert (await client.post("/api/login", json={"password": PASSWORD}, headers=SENT_BY_PAGE)).status == 429


async def test_change_password(tmp_path):
    sink, _ = page_sink(web_cfg(), tmp_path)
    async with TestClient(TestServer(sink.app())) as client:
        await sign_in(client)
        r = await client.post("/api/password", json={"current": "wrong", "new": "new-password"}, headers=SENT_BY_PAGE)
        assert r.status == 403
        r = await client.post("/api/password", json={"current": PASSWORD, "new": "new-password"}, headers=SENT_BY_PAGE)
        assert r.status == 200
        assert (await client.get("/api/state")).status == 200  # this browser stays signed in
    async with TestClient(TestServer(sink.app())) as other:
        assert (await other.post("/api/login", json={"password": PASSWORD}, headers=SENT_BY_PAGE)).status == 403
        await sign_in(other, "new-password")
    stored = read_file(tmp_path / "config.toml")
    assert stored["web_password"] == "" and verify_password("new-password", stored["web_password_hash"])


async def test_settings_page(tmp_path, monkeypatch):
    monkeypatch.setenv("PROXMOX2MQTT_MQTT_HOST", "broker-from-env")
    (tmp_path / "config.toml").write_text('poll = 30\n[pve]\nurl = "https://pve:8006"\ntoken_id = "monitor@pve!sm"\ntoken_secret = "pve-secret-value"\n')
    (tmp_path / "config.toml").chmod(0o640)
    c = web_cfg(mqtt_host="broker-from-env")
    sink, restarts = page_sink(c, tmp_path)
    async with TestClient(TestServer(sink.app())) as client:
        assert (await client.get("/api/settings")).status == 401
        await sign_in(client)
        data = await (await client.get("/api/settings")).json()
        flat = {s["name"]: s for g in data["groups"] for s in g["settings"]}
        assert flat["pve_token_secret"] == {**flat["pve_token_secret"], "value": None, "set": True, "secret": True}
        assert flat["mqtt_host"]["locked"] and not flat["poll"]["locked"]
        assert "pve-secret-value" not in str(data) and set(flat) == EDITABLE

        save = lambda changes, **h: client.post("/api/settings", json={"changes": changes}, headers=h)  # noqa: E731
        assert (await save({"poll": 60})).status == 403  # not sent by the page
        assert (await save({"poll": 60}, **SENT_BY_PAGE, Origin="https://evil.example")).status == 403
        r = await save({"poll": 2}, **SENT_BY_PAGE)
        assert r.status == 400 and "poll" in (await r.json())["error"]
        assert (await save({"mqtt_host": "x"}, **SENT_BY_PAGE)).status == 400  # set by the environment
        assert (await save({"web_password_hash": "x"}, **SENT_BY_PAGE)).status == 400  # not editable
        assert (await save({"pve_url": "https://a\nb"}, **SENT_BY_PAGE)).status == 400
        assert not restarts
        r = await save({"poll": 45, "pve_token_secret": "", "mqtt_port": "1884", "smart_details": False, "pbs_name": 'b"ack\\up'}, **SENT_BY_PAGE)
        assert r.status == 200 and (await r.json())["restarting"]
    assert restarts == [1]
    text = (tmp_path / "config.toml").read_text()
    data = tomllib.loads(text)
    assert data["poll"] == 45 and data["pve"]["token_secret"] == "pve-secret-value"  # empty secret field: kept
    assert data["mqtt"]["port"] == 1884 and data["smart_details"] is False and data["pbs"]["name"] == 'b"ack\\up'
    assert "broker-from-env" not in text  # values from the environment stay out of the file
    assert (tmp_path / "config.toml").stat().st_mode & 0o777 == 0o640  # permissions kept
    loaded = load(tmp_path / "config.toml", {})
    assert loaded.poll == 45 and loaded.pve_token_secret == "pve-secret-value"


async def test_not_configured_yet_serves_the_page(tmp_path):
    sink, restarts = page_sink(cfg(pve_url="", pve_token_secret="", web_password=""), tmp_path, not_configured="pve_url must start with https://")
    async with TestClient(TestServer(sink.app())) as client:
        r = await client.post("/api/setup", json={"code": sink.setup_code, "password": "long enough"}, headers=SENT_BY_PAGE)
        assert r.status == 200  # the password can be set before Proxmox is
        state = await (await client.get("/api/state")).json()
        assert state["not_configured"].startswith("pve_url") and state["snapshot"] is None
        r = await client.post("/api/settings", json={"changes": {"pve_url": "https://pve:8006", "pve_token_id": "m@pve!t",
                                                                  "pve_token_secret": "s3cret"}}, headers=SENT_BY_PAGE)
        assert r.status == 200 and restarts == [1]
    assert load(tmp_path / "config.toml", {}).pve_url == "https://pve:8006"


def test_render_round_trips_every_kind_of_value(tmp_path):
    values = {"poll": 12.5, "mqtt_port": 8883, "mqtt_tls": True, "pve_url": "https://x:8006", "pbs_name": 'odd "name" \\ \x7f ü 😀',
              "web_oidc_allowed_users": "a,b", "log_level": "DEBUG"}
    (tmp_path / "c.toml").write_text(render(values))
    assert read_file(tmp_path / "c.toml") == values


def test_password_hash():
    h = hash_password("pa:ss wörd")
    assert h.startswith("scrypt$") and verify_password("pa:ss wörd", h) and not verify_password("other", h)
    assert not verify_password("x", "garbage") and not verify_password("x", "scrypt$1$2$3$!!$!!")


def test_apply_refuses_unknown_and_checks_everything(tmp_path):
    c = cfg()
    with pytest.raises(ConfigError, match="cannot be changed"):
        apply(c, {"sysfs_root": "/"}, tmp_path / "c.toml")
    with pytest.raises(ConfigError, match="web_session_hours"):
        apply(c, {"web_session_hours": 0}, tmp_path / "c.toml")


async def test_a_list_in_the_file_survives_a_save(tmp_path):
    (tmp_path / "config.toml").write_text('[web]\noidc_allowed_users = ["alice", "bob"]\n')
    sink, _ = page_sink(web_cfg(web_oidc_allowed_users="alice,bob"), tmp_path)
    async with TestClient(TestServer(sink.app())) as client:
        await sign_in(client)
        assert (await client.post("/api/settings", json={"changes": {"poll": 45}}, headers=SENT_BY_PAGE)).status == 200
    assert load(tmp_path / "config.toml", {}).web_oidc_allowed_users == "alice,bob"


async def test_behind_a_trusted_proxy(tmp_path):
    sink, _ = page_sink(web_cfg(web_trusted_proxies="127.0.0.1", web_public_url="https://mon.example.com"), tmp_path)
    async with TestClient(TestServer(sink.app())) as client:
        bad = {**SENT_BY_PAGE, "X-Forwarded-For": "203.0.113.9"}
        for _ in range(5):
            assert (await client.post("/api/login", json={"password": "nope"}, headers=bad)).status == 403
        assert (await client.post("/api/login", json={"password": PASSWORD}, headers=bad)).status == 429
        # Someone else behind the same proxy is not locked out, and the public address is a valid Origin.
        ok = {**SENT_BY_PAGE, "X-Forwarded-For": "198.51.100.7", "Origin": "https://mon.example.com"}
        assert (await client.post("/api/login", json={"password": PASSWORD}, headers=ok)).status == 200
        other = {**SENT_BY_PAGE, "X-Forwarded-For": "198.51.100.7", "Origin": "https://evil.example"}
        assert (await client.post("/api/login", json={"password": PASSWORD}, headers=other)).status == 403


async def test_untrusted_forwarded_for_is_ignored(tmp_path):
    sink, _ = page_sink(web_cfg(), tmp_path)
    async with TestClient(TestServer(sink.app())) as client:
        for n in range(5):
            h = {**SENT_BY_PAGE, "X-Forwarded-For": f"203.0.113.{n}"}
            await client.post("/api/login", json={"password": "nope"}, headers=h)
        h = {**SENT_BY_PAGE, "X-Forwarded-For": "203.0.113.99"}
        assert (await client.post("/api/login", json={"password": PASSWORD}, headers=h)).status == 429


async def test_password_change_is_throttled(tmp_path):
    sink, _ = page_sink(web_cfg(), tmp_path)
    async with TestClient(TestServer(sink.app())) as client:
        await sign_in(client)
        for _ in range(5):
            r = await client.post("/api/password", json={"current": "guess", "new": "new-password"}, headers=SENT_BY_PAGE)
            assert r.status == 403
        r = await client.post("/api/password", json={"current": PASSWORD, "new": "new-password"}, headers=SENT_BY_PAGE)
        assert r.status == 429


async def test_password_from_the_environment_cannot_be_changed(tmp_path, monkeypatch):
    monkeypatch.setenv("PROXMOX2MQTT_WEB_PASSWORD", PASSWORD)
    sink, _ = page_sink(web_cfg(), tmp_path)
    async with TestClient(TestServer(sink.app())) as client:
        await sign_in(client)
        assert (await (await client.get("/api/session")).json())["password_locked"]
        r = await client.post("/api/password", json={"current": PASSWORD, "new": "new-password"}, headers=SENT_BY_PAGE)
        assert r.status == 409


async def test_sign_ins_survive_the_restart_after_a_save(tmp_path):
    sink, _ = page_sink(web_cfg(), tmp_path)
    async with TestClient(TestServer(sink.app())) as client:
        await sign_in(client)
        sid = next(iter(sink.sessions))
    sink._keep_sessions()
    assert (tmp_path / ".sessions.json").stat().st_mode & 0o077 == 0
    again, _ = page_sink(web_cfg(), tmp_path)
    assert sid in again.sessions and not (tmp_path / ".sessions.json").exists()
    sink._keep_sessions()
    nopass, _ = page_sink(cfg(web_password=""), tmp_path)  # no password any more: nothing is resumed
    assert not nopass.sessions and not (tmp_path / ".sessions.json").exists()
    sink._keep_sessions()
    changed, _ = page_sink(web_cfg(web_password="another-password"), tmp_path)  # password changed meanwhile
    assert not changed.sessions
    sink._keep_sessions()
    data = json.loads((tmp_path / ".sessions.json").read_text())
    data["at"] -= 600
    (tmp_path / ".sessions.json").write_text(json.dumps(data))
    late, _ = page_sink(web_cfg(), tmp_path)  # a leftover file from long ago
    assert not late.sessions
