"""Single sign-on for the web dashboard with OpenID Connect (authentik, Keycloak, ...).

Authorization code flow with PKCE (S256), a state and a nonce. Nothing about a sign-in in progress is kept
on the server: state, verifier, nonce and start time travel in a cookie of their own (one per sign-in, so
two tabs can sign in at once), signed with a key that is new each time the service starts. So a flood of
/auth/login requests costs nothing and cannot push anyone's sign-in out.
The ID token comes straight from the provider's token endpoint over verified HTTPS, so its signature is
not checked again (OpenID Connect Core 3.1.3.7); its issuer, audience, expiry and nonce are.
Sessions live in memory: after a restart people sign in again (with SSO that is one redirect).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import aiohttp

from ..config import Config

log = logging.getLogger("proxmox2mqtt.web")

SESSION_COOKIE = "sm_session"
LOGIN_COOKIE = "sm_login_"  # + the first characters of the sign-in's state
LOGIN_SECONDS = 600  # time to finish signing in at the provider
MAX_SESSIONS = 500
DISCOVERY_RETRY = 10  # seconds before asking an unreachable provider again


class LoginError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Session:
    user: str
    groups: list[str]
    expires: float
    id_token: str = ""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _jwt_claims(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError) as exc:
        raise LoginError(502, "the sign-in provider sent an unreadable ID token") from exc
    if not isinstance(claims, dict):
        raise LoginError(502, "the sign-in provider sent an unreadable ID token")
    return claims


def login_cookie_name(state: str) -> str:
    return LOGIN_COOKIE + state[:16]


def _split(text: str) -> set[str]:
    return {x.strip().lower() for x in text.split(",") if x.strip()}


class OidcLogin:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.issuer = cfg.web_oidc_issuer
        self.public_url = cfg.web_public_url.rstrip("/")
        self.redirect_uri = self.public_url + "/auth/callback"
        self.secure_cookies = self.public_url.startswith("https://")
        self.allowed_users = _split(cfg.web_oidc_allowed_users)
        self.allowed_groups = _split(cfg.web_oidc_allowed_groups)
        self.sessions: dict[str, Session] = {}
        self._key = secrets.token_bytes(32)  # signs the sign-in cookies; new at every start
        self._meta: dict | None = None
        self._meta_failed = 0.0
        self._http: aiohttp.ClientSession | None = None

    # ---- the provider ----------------------------------------------------------------------------

    def _client(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        return self._http

    async def close(self) -> None:
        if self._http is not None:
            await self._http.close()

    async def metadata(self) -> dict:
        if self._meta is not None:
            return self._meta
        if time.time() - self._meta_failed < DISCOVERY_RETRY:
            raise LoginError(502, "the sign-in provider is not reachable; try again in a moment")
        url = self.issuer.rstrip("/") + "/.well-known/openid-configuration"
        try:
            async with self._client().get(url) as r:
                if r.status != 200:
                    raise LoginError(502, f"the sign-in provider answered HTTP {r.status} for its configuration")
                meta = await r.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            self._meta_failed = time.time()
            log.error("Single sign-on: cannot read %s: %s", url, exc)
            raise LoginError(502, "the sign-in provider is not reachable; try again in a moment") from exc
        if not isinstance(meta, dict) or not all(isinstance(meta.get(k), str) for k in ("issuer", "authorization_endpoint", "token_endpoint")):
            raise LoginError(502, "the sign-in provider's configuration is incomplete")
        if meta["issuer"].rstrip("/") != self.issuer.rstrip("/"):
            raise LoginError(502, f"web_oidc_issuer does not match the provider's issuer {meta['issuer']}")
        self._meta = meta
        return meta

    # ---- sessions ------------------------------------------------------------------------------------

    def session(self, sid: str | None) -> Session | None:
        if not sid:
            return None
        s = self.sessions.get(sid)
        if s and s.expires > time.time():
            return s
        self.sessions.pop(sid, None)
        return None

    def _tidy(self) -> None:
        now = time.time()
        for sid in [k for k, v in self.sessions.items() if v.expires <= now]:
            del self.sessions[sid]
        while len(self.sessions) >= MAX_SESSIONS:
            self.sessions.pop(next(iter(self.sessions)))

    # ---- the steps --------------------------------------------------------------------------------------

    def _sign(self, data: bytes) -> str:
        return _b64url(hmac.new(self._key, data, hashlib.sha256).digest())

    def _pack(self, state: str, verifier: str, nonce: str) -> str:
        data = json.dumps({"s": state, "v": verifier, "n": nonce, "t": round(time.time())}, separators=(",", ":")).encode()
        return _b64url(data) + "." + self._sign(data)

    def _unpack(self, cookie: str | None, state: str) -> dict:
        refused = LoginError(400, "this sign-in has expired, was already used, or was started in another browser; start again")
        if not cookie or "." not in cookie:
            raise refused
        body, sig = cookie.rsplit(".", 1)
        try:
            data = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        except ValueError:
            raise refused from None
        if not hmac.compare_digest(sig, self._sign(data)):
            raise refused
        try:
            got = json.loads(data)
        except ValueError:
            raise refused from None
        if not isinstance(got, dict) or not hmac.compare_digest(str(got.get("s", "")), state):
            raise refused
        if not isinstance(got.get("t"), int) or time.time() - got["t"] > LOGIN_SECONDS:
            raise refused
        return got

    async def start(self) -> tuple[str, str, str]:
        """Begin a sign-in: returns (provider URL to send the browser to, login cookie name, its value)."""
        meta = await self.metadata()
        state, verifier, nonce = (secrets.token_urlsafe(32) for _ in range(3))
        query = {
            "response_type": "code",
            "client_id": self.cfg.web_oidc_client_id,
            "redirect_uri": self.redirect_uri,
            "scope": "openid profile email",
            "state": state,
            "nonce": nonce,
            "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
            "code_challenge_method": "S256",
        }
        return meta["authorization_endpoint"] + "?" + urlencode(query), login_cookie_name(state), self._pack(state, verifier, nonce)

    async def finish(self, query: dict[str, str], cookies: dict[str, str]) -> str:
        """The provider sent the browser back: check it, fetch the user, return a new session id."""
        if "error" in query:
            raise LoginError(403, f"sign-in refused: {query.get('error_description') or query['error']}")
        state = query.get("state", "")
        pending = self._unpack(cookies.get(login_cookie_name(state)) if state else None, state)
        code = query.get("code")
        if not code:
            raise LoginError(400, "the sign-in provider sent no code")
        meta = await self.metadata()
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
                "client_id": self.cfg.web_oidc_client_id, "code_verifier": pending["v"]}
        if self.cfg.web_oidc_client_secret:
            form["client_secret"] = self.cfg.web_oidc_client_secret
        try:
            async with self._client().post(meta["token_endpoint"], data=form, headers={"Accept": "application/json"}) as r:
                tokens = await r.json(content_type=None)
                if r.status != 200 or not isinstance(tokens, dict):
                    detail = tokens.get("error_description") or tokens.get("error") if isinstance(tokens, dict) else None
                    log.warning("Single sign-on: token request refused (HTTP %s): %s", r.status, detail)
                    raise LoginError(502, "the sign-in provider refused the code (check the client id and secret)")
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise LoginError(502, "the sign-in provider is not reachable; try again in a moment") from exc
        id_token = tokens.get("id_token")
        if not isinstance(id_token, str):
            raise LoginError(502, "the sign-in provider sent no ID token")
        claims = _jwt_claims(id_token)
        aud = claims.get("aud")
        audiences = aud if isinstance(aud, list) else [aud]
        if str(claims.get("iss", "")).rstrip("/") != meta["issuer"].rstrip("/"):
            raise LoginError(403, "the ID token is from another issuer")
        if self.cfg.web_oidc_client_id not in audiences:
            raise LoginError(403, "the ID token is for another application")
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)) or exp < time.time() - 60:
            raise LoginError(403, "the ID token has expired; check this machine's clock")
        if not hmac.compare_digest(str(claims.get("nonce", "")), str(pending["n"])):
            raise LoginError(403, "the ID token does not belong to this sign-in")
        # Groups and names may be only in userinfo (depends on the provider's settings).
        info = await self._userinfo(meta, tokens.get("access_token"))
        if info.get("sub") != claims.get("sub"):  # OpenID Connect Core 5.3.2: must be the same user
            info = {}
        claims = info | claims if info else claims
        user = str(claims.get("preferred_username") or claims.get("email") or claims.get("sub") or "?")
        groups = [str(g) for g in claims.get("groups") or [] if isinstance(g, (str, int))]
        if not self._allowed(claims, groups):
            log.warning("Single sign-on: %s signed in but is not allowed (web_oidc_allowed_users / _groups)", user)
            raise LoginError(403, f"{user} is not allowed to see this dashboard")
        self._tidy()
        sid = secrets.token_urlsafe(32)
        self.sessions[sid] = Session(user, groups, time.time() + self.cfg.web_session_hours * 3600, id_token)
        log.info("Single sign-on: %s signed in", user)
        return sid

    async def _userinfo(self, meta: dict, access_token: object) -> dict:
        url = meta.get("userinfo_endpoint")
        if not isinstance(url, str) or not isinstance(access_token, str):
            return {}
        try:
            async with self._client().get(url, headers={"Authorization": f"Bearer {access_token}"}) as r:
                info = await r.json(content_type=None) if r.status == 200 else {}
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return {}
        return info if isinstance(info, dict) else {}

    def _allowed(self, claims: dict, groups: list[str]) -> bool:
        if not self.allowed_users and not self.allowed_groups:
            return True
        # Only the username: it is unique in authentik and users can't change it by default. E-mail addresses
        # are neither unique nor always checked, so someone could give themselves an allowed one.
        username = str(claims.get("preferred_username", "")).lower()
        return bool(username and username in self.allowed_users) or bool({g.lower() for g in groups} & self.allowed_groups)

    def end(self, sid: str | None) -> str:
        """Sign out here; returns where to send the browser (the provider's sign-out page when it has one)."""
        s = self.sessions.pop(sid, None) if sid else None
        end = (self._meta or {}).get("end_session_endpoint")
        if isinstance(end, str) and end:
            query = {"post_logout_redirect_uri": self.public_url + "/", "client_id": self.cfg.web_oidc_client_id}
            if s and s.id_token:
                query["id_token_hint"] = s.id_token
            return end + "?" + urlencode(query)
        return self.public_url + "/"
