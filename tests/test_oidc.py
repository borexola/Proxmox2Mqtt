"""Single sign-on (OpenID Connect) for the web dashboard, against a fake provider shaped like authentik."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from proxmox2mqtt.app import Monitor
from proxmox2mqtt.config import ConfigError
from proxmox2mqtt.sinks.web import WebSink

from .fakes import FakeApi, FakePbs
from .test_monitor import cfg


def _jwt(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'RS256'})}.{enc(claims)}.sig"


class FakeAuthentik:
    """Discovery, token and userinfo endpoints. The test plays the browser at the authorize step."""

    def __init__(self) -> None:
        self.codes: dict[str, dict] = {}  # code -> what the authorize step was asked
        self.token_requests: list[dict] = []
        self.user = {"sub": "abc123", "preferred_username": "alice", "email": "alice@example.com", "groups": ["admins"]}
        self.claims_override: dict = {}
        self.base = ""

    def app(self) -> web.Application:
        async def discovery(request):
            return web.json_response({
                "issuer": self.base + "/application/o/proxmox2mqtt/",
                "authorization_endpoint": self.base + "/application/o/authorize/",
                "token_endpoint": self.base + "/application/o/token/",
                "userinfo_endpoint": self.base + "/application/o/userinfo/",
                "end_session_endpoint": self.base + "/application/o/proxmox2mqtt/end-session/",
            })

        async def token(request):
            form = dict(await request.post())
            self.token_requests.append(form)
            asked = self.codes.pop(form.get("code", ""), None)
            if not asked or form.get("client_secret") != "client-secret-value":
                return web.json_response({"error": "invalid_grant"}, status=400)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
            if challenge != asked["code_challenge"] or form["redirect_uri"] != asked["redirect_uri"]:
                return web.json_response({"error": "invalid_grant"}, status=400)
            claims = {"iss": self.base + "/application/o/proxmox2mqtt/", "aud": "sm-client", "exp": time.time() + 300,
                      "nonce": asked["nonce"], "sub": "abc123", "preferred_username": "alice"}
            claims |= self.claims_override
            return web.json_response({"id_token": _jwt(claims), "access_token": "access-token-value", "token_type": "Bearer"})

        async def userinfo(request):
            if request.headers.get("Authorization") != "Bearer access-token-value":
                return web.json_response({}, status=401)
            return web.json_response(self.user)

        app = web.Application()
        app.router.add_get("/application/o/proxmox2mqtt/.well-known/openid-configuration", discovery)
        app.router.add_post("/application/o/token/", token)
        app.router.add_get("/application/o/userinfo/", userinfo)
        return app

    def authorize(self, url: str) -> str:
        """What authentik does after the user signs in: remember the request, send back a code."""
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert q["response_type"] == "code" and q["client_id"] == "sm-client" and q["code_challenge_method"] == "S256"
        assert "openid" in q["scope"].split()
        code = f"code-{len(self.codes)}-{time.time()}"
        self.codes[code] = q
        return f"/auth/callback?code={code}&state={q['state']}"


@pytest.fixture
async def idp():
    fake = FakeAuthentik()
    server = TestServer(fake.app())
    await server.start_server()
    fake.base = str(server.make_url("")).rstrip("/")
    yield fake
    await server.close()


async def dashboard(idp: FakeAuthentik, **kw) -> tuple[WebSink, TestClient]:
    c = cfg(web_public_url="http://dash.test", web_oidc_issuer=idp.base + "/application/o/proxmox2mqtt/",
            web_oidc_client_id="sm-client", web_oidc_client_secret="client-secret-value", **kw)
    # The issuer must be https in real use; the fake runs on http.
    sink = WebSink(c)
    sink.update(await Monitor(c, FakeApi(), FakePbs()).read(), True)
    client = TestClient(TestServer(sink.app()))
    await client.start_server()
    return sink, client


async def sign_in(client: TestClient, idp: FakeAuthentik):
    r = await client.get("/api/state")  # the page reads this, learns it must sign in with SSO, goes to /auth/login
    assert r.status == 401 and r.headers["X-Login"] == "sso"
    r = await client.get("/auth/login", allow_redirects=False)
    assert r.status == 302 and r.headers["Location"].startswith(idp.base + "/application/o/authorize/?")
    return await client.get(idp.authorize(r.headers["Location"]), allow_redirects=False)


async def test_sign_in_and_out(idp):
    sink, client = await dashboard(idp)
    async with client:
        assert (await client.get("/api/state")).headers.get("X-Login") == "sso"
        r = await sign_in(client, idp)
        assert r.status == 302 and r.headers["Location"] == "http://dash.test/"
        assert "HttpOnly" in r.headers.getall("Set-Cookie")[0] and "SameSite=Lax" in r.headers.getall("Set-Cookie")[0]
        assert (await client.get("/api/state")).status == 200
        info = await (await client.get("/api/session")).json()
        assert info["user"] == "alice" and info["logout"] and info["sso"]
        # One token request, with the PKCE verifier and the client secret; the page never sees either.
        assert len(idp.token_requests) == 1 and "client-secret-value" not in await r.text()
        r = await client.get("/auth/logout", allow_redirects=False)
        loc = r.headers["Location"]
        assert loc.startswith(idp.base + "/application/o/proxmox2mqtt/end-session/?") and "id_token_hint" in loc
        assert (await client.get("/api/state")).status == 401
        assert not sink.oidc.sessions


async def test_a_sign_in_works_once_and_only_in_the_browser_that_started(idp):
    sink, client = await dashboard(idp)
    async with client:
        r = await client.get("/auth/login", allow_redirects=False)
        back = idp.authorize(r.headers["Location"])
        async with TestClient(TestServer(sink.app())) as elsewhere:  # another browser: no sign-in cookie
            r = await elsewhere.get(back, allow_redirects=False)
            assert r.status == 400 and "start again" in await r.text()
        r = await client.get(back, allow_redirects=False)  # the right browser: works, and its cookie goes
        assert r.status == 302 and not [c for c in client.session.cookie_jar if c.key.startswith("sm_login_")]
        assert (await client.get(back, allow_redirects=False)).status == 400  # once: its cookie is gone
        assert (await client.get("/auth/callback?code=x&state=forged", allow_redirects=False)).status == 400
        assert len(sink.oidc.sessions) == 1


async def test_a_forged_or_old_sign_in_cookie_is_refused(idp):
    sink, client = await dashboard(idp)
    async with client:
        r = await client.get("/auth/login", allow_redirects=False)
        back = idp.authorize(r.headers["Location"])
        (cookie,) = [c for c in client.session.cookie_jar if c.key.startswith("sm_login_")]
    body, sig = cookie.value.rsplit(".", 1)
    data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    async with TestClient(TestServer(sink.app())) as attacker:
        for change in ({"n": "attacker-nonce"}, {"t": data["t"] - 700}, {}):  # changed contents, too old, signature cut
            forged = base64.urlsafe_b64encode(json.dumps(data | change).encode()).rstrip(b"=").decode()
            value = f"{forged}.{sig}" if change else forged
            r = await attacker.get(back, allow_redirects=False, headers={"Cookie": f"{cookie.key}={value}"})
            assert r.status == 400
        # The genuine cookie still works (same key until the service restarts).
        r = await attacker.get(back, allow_redirects=False, headers={"Cookie": f"{cookie.key}={cookie.value}"})
        assert r.status == 302
    assert len(idp.token_requests) == 1  # only the genuine one reached the provider


async def test_a_flood_of_sign_ins_does_not_push_anyone_out_and_two_tabs_work(idp):
    sink, client = await dashboard(idp)
    async with client:
        tab1 = idp.authorize((await client.get("/auth/login", allow_redirects=False)).headers["Location"])
        tab2 = idp.authorize((await client.get("/auth/login", allow_redirects=False)).headers["Location"])
        other = TestClient(TestServer(sink.app()))  # someone else hammering the login page
        async with other:
            for _ in range(300):
                await other.get("/auth/login", allow_redirects=False)
        assert (await client.get(tab1, allow_redirects=False)).status == 302
        assert (await client.get(tab2, allow_redirects=False)).status == 302
        assert len(sink.oidc.sessions) == 2 and not hasattr(sink.oidc, "pending")


async def test_abandoned_sign_ins_do_not_pile_up_in_the_browser(idp):
    sink, client = await dashboard(idp)
    async with client:
        for _ in range(40):  # signed out, reloading the page without finishing at the provider
            assert (await client.get("/auth/login", allow_redirects=False)).status == 302
            assert len([c for c in client.session.cookie_jar if c.key.startswith("sm_login_")]) <= 6
        r = await sign_in(client, idp)  # still works
        assert r.status == 302
        assert (await client.get("/api/state")).status == 200


@pytest.mark.parametrize("override, message", [
    ({"nonce": "other"}, "does not belong to this sign-in"),
    ({"aud": "another-app"}, "for another application"),
    ({"iss": "https://evil/"}, "another issuer"),
    ({"exp": 1000}, "expired"),
])
async def test_bad_id_tokens_are_refused(idp, override, message):
    sink, client = await dashboard(idp)
    idp.claims_override = override
    async with client:
        r = await sign_in(client, idp)
        assert r.status == 403 and message in await r.text()
        assert not sink.oidc.sessions


async def test_allow_lists(idp):
    _, client = await dashboard(idp, web_oidc_allowed_users="someone-else")
    async with client:
        r = await sign_in(client, idp)
        assert r.status == 403 and "alice is not allowed" in await r.text()
    # Groups come from userinfo here (not in the ID token).
    _, client = await dashboard(idp, web_oidc_allowed_users="someone-else", web_oidc_allowed_groups="Admins")
    async with client:
        assert (await sign_in(client, idp)).status == 302
    _, client = await dashboard(idp, web_oidc_allowed_users="ALICE")  # usernames match without regard to case
    async with client:
        assert (await sign_in(client, idp)).status == 302
    # An e-mail address is not enough: in authentik users may set it themselves, and it is not unique.
    _, client = await dashboard(idp, web_oidc_allowed_users="alice@example.com")
    async with client:
        assert (await sign_in(client, idp)).status == 403


async def test_userinfo_of_another_or_no_subject_is_ignored(idp):
    _, client = await dashboard(idp, web_oidc_allowed_groups="admins")  # the group is only in userinfo
    idp.user = {k: v for k, v in idp.user.items() if k != "sub"}
    async with client:
        assert (await sign_in(client, idp)).status == 403


async def test_expired_session_signs_in_again(idp):
    sink, client = await dashboard(idp)
    async with client:
        await sign_in(client, idp)
        for s in sink.oidc.sessions.values():
            s.expires = time.time() - 1
        assert (await client.get("/api/state")).status == 401


async def test_password_still_works_next_to_sso(idp):
    _, client = await dashboard(idp, web_password="pw")
    async with client:
        auth = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()}
        assert (await client.get("/api/state", headers=auth)).status == 200
        info = await (await client.get("/api/session", headers=auth)).json()
        assert info["user"] == "admin" and not info["logout"]


async def test_provider_down_gives_a_clear_page():
    c = cfg(web_public_url="http://dash.test", web_oidc_issuer="https://127.0.0.1:9/application/o/x/", web_oidc_client_id="sm")
    sink = WebSink(c)
    async with TestClient(TestServer(sink.app())) as client:
        r = await client.get("/auth/login", allow_redirects=False)
        assert r.status == 502 and "not reachable" in await r.text()


def test_sso_settings_are_checked():
    with pytest.raises(ConfigError, match="web_public_url"):
        cfg(web_oidc_issuer="https://auth.example/application/o/sm/", web_oidc_client_id="x").check()
    with pytest.raises(ConfigError, match="web_oidc_client_id"):
        cfg(web_oidc_issuer="https://auth.example/application/o/sm/", web_public_url="https://dash").check()
    with pytest.raises(ConfigError, match="https"):
        cfg(web_oidc_issuer="http://auth.example/", web_oidc_client_id="x", web_public_url="https://dash").check()
