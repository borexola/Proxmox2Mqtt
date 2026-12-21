"""Web dashboard: everything the monitor knows, plus its settings.

  GET /            the dashboard (proxmox2mqtt/web/index.html, app.js, style.css; no outside requests)
  GET /api/state   JSON: the latest read and recent notifications
  GET /api/history JSON: chart data (24 h per node, 6 h per guest, one point a minute)
  GET /healthz     "ok" (no data, no password), for health checks
  GET /auth/login, /auth/callback, /auth/logout   single sign-on (OpenID Connect), when web_oidc_issuer is set

  GET /api/session, POST /api/setup, /api/login, /api/password    sign-in (first start: set the password)
  GET /api/settings, POST /api/settings                            the settings (saved, then the service restarts)

Read-only towards Proxmox: nothing here sends a write to Proxmox VE or PBS. The page can change only this
program's own settings file. Every request that changes something must carry X-Requested-With: proxmox2mqtt
(a cross-site form cannot), and a password or single sign-on session is needed for everything but the page
files, /healthz and signing in. HTTP basic auth works too, for scripts. Put it behind HTTPS (a reverse proxy)
when it leaves the LAN.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
import time
from collections import deque
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from .. import __version__
from ..config import Config, ConfigError, config_path
from ..events import Event
from ..model import Snapshot, percent
from ..settings import apply, describe, from_env, hash_password, save, verify_password
from ..updates import UpdateChecker
from .oidc import LOGIN_COOKIE, LOGIN_SECONDS, SESSION_COOKIE, LoginError, OidcLogin, Session, login_cookie_name

log = logging.getLogger("proxmox2mqtt.web")
STATIC = Path(__file__).resolve().parent.parent / "web"
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"), "/style.css": ("style.css", "text/css"),
         "/favicon.svg": ("favicon.svg", "image/svg+xml")}
OPEN_PATHS = {"/healthz", "/api/session", "/api/setup", "/api/login", "/auth/login", "/auth/callback", "/auth/logout"}
MAX_FAILURES = 5  # wrong passwords or setup codes from one address ...
LOCK_SECONDS = 300  # ... before it has to wait this long
MIN_PASSWORD = 8
RESTART_DELAY = 1.0  # seconds: the answer reaches the page first
MAX_EVENTS = 300
HISTORY_SECONDS = 24 * 3600  # node charts: 1 h, 6 h and 24 h
GUEST_HISTORY_SECONDS = 6 * 3600  # each guest's CPU and memory, for its small chart
HISTORY_STEP = 60  # at most one point a minute: 24 h is 1,440 points per node
RETRY_SECONDS = 30
MAX_LOGIN_COOKIES = 5  # unfinished sign-ins a browser may carry before they are cleared
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'",
}


async def _json(request: web.Request) -> dict:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


def _compressed(request: web.Request, body: bytes) -> web.Response:
    resp = web.Response(body=body, content_type="application/json")
    if len(body) > 2048:
        resp.enable_compression()
    return resp


class WebSink:
    name = "web"

    def __init__(self, cfg: Config, *, not_configured: str | None = None, path: Path | None = None) -> None:
        self.cfg = cfg
        self.not_configured = not_configured  # why monitoring has not started (the settings are incomplete)
        self.config_path = Path(path) if path else config_path()
        self.restart = self._reexec  # applies saved settings; tests replace it
        self.sessions: dict[str, Session] = {}  # password sign-ins (single sign-on keeps its own)
        self._failures: dict[str, tuple[int, float]] = {}
        self._basic_ok: dict[str, float] = {}
        self.snapshot: Snapshot | None = None
        self.api_ok = False
        self.updated: float | None = None
        self.events: deque[dict] = deque(maxlen=MAX_EVENTS)
        self.history: dict[str, deque[tuple]] = {}  # node -> (time, cpu, mem %, iowait, cpu temp, net in, net out)
        self.guest_history: dict[str, deque[tuple]] = {}  # vmid -> (time, cpu, mem %)
        self._state = b"{}"
        self._dirty = True
        self._history = b"{}"
        self._history_dirty = True
        self._files = {path: (STATIC / name).read_bytes() for path, (name, _) in FILES.items()}
        self.oidc = OidcLogin(cfg) if cfg.web_oidc_issuer else None
        self.updates = UpdateChecker() if cfg.update_check else None
        self._shown_update = None
        # First start: whoever opens the page sets the password, but only with this code from the log.
        self.setup_code = None
        self._resume_sessions()
        if self.needs_password():
            raw = base64.b32encode(secrets.token_bytes(5)).decode()
            self.setup_code = raw[:4] + "-" + raw[4:]

    # ---- input from the monitor --------------------------------------------------------

    def update(self, snapshot: Snapshot | None, api_ok: bool) -> None:
        if snapshot is not None:
            self.snapshot = snapshot
            self._record(snapshot)
        self.api_ok = api_ok
        self.updated = time.time()
        self._dirty = True

    def live(self, snapshot: Snapshot) -> None:
        """A quick read between full ones: newer host values for the page (MQTT does not get these)."""
        if self.api_ok:
            self.snapshot = snapshot
            self.updated = time.time()
            self._dirty = True

    def notify(self, events: list[Event]) -> None:
        for ev in events:
            self.events.appendleft(ev.to_dict())
        self._dirty = True

    @staticmethod
    def _add(h: deque, point: tuple, keep: float) -> None:
        if h and point[0] - h[-1][0] < HISTORY_STEP:
            return
        h.append(point)
        while h and h[0][0] < point[0] - keep:
            h.popleft()

    def _record(self, snap: Snapshot) -> None:
        t = round(snap.time)
        for n in snap.nodes.values():
            temp = next((r.value for r in n.sensors if r.key in ("cpu_package", "cpu_tctl")), None)
            if temp is None:
                temp = next((r.value for r in n.sensors if r.kind == "temperature" and r.key.startswith("cpu")), None)
            point = (t, n.cpu, percent(n.mem_used, n.mem_total), n.iowait, temp, n.net_in_rate, n.net_out_rate)
            self._add(self.history.setdefault(n.name, deque()), point, HISTORY_SECONDS)
        for g in snap.guests.values():
            point = (t, g.cpu if g.status == "running" else None, percent(g.mem_used, g.mem_total) if g.status == "running" else None)
            self._add(self.guest_history.setdefault(str(g.vmid), deque()), point, GUEST_HISTORY_SECONDS)
        for name in [k for k in self.history if k not in snap.nodes]:
            del self.history[name]
        vmids = {str(g.vmid) for g in snap.guests.values()}
        for vmid in [k for k in self.guest_history if k not in vmids]:
            del self.guest_history[vmid]
        self._history_dirty = True

    # ---- what the page reads -------------------------------------------------------------

    def state(self) -> dict:
        cfg = self.cfg
        snap = self.snapshot
        data = snap.to_dict() if snap else None
        if snap and data:
            # Units and labels the page needs, which the plain data does not carry.
            for nd, n in zip(data["nodes"], snap.nodes.values(), strict=True):
                nd["sensors"] = [asdict(r) | {"unit": r.unit} for r in n.sensors]
            for gd, g in zip(data["guests"], snap.guests.values(), strict=True):
                fs = g.fullest_fs
                gd["label"] = g.label
                gd["fs_fullest"] = {"mountpoint": fs.mountpoint, "used_percent": fs.used_percent} if fs else None
            for dd, d in zip(data["disks"], snap.disks.values(), strict=True):
                dd["key"] = d.key
            if snap.pbs:
                data["pbs"]["datastores"] = {k: asdict(v) | {"used_percent": v.used_percent, "problem": v.problem} for k, v in snap.pbs.datastores.items()}
                data["pbs"]["jobs"] = {k: asdict(v) | {"failed": v.failed} for k, v in snap.pbs.jobs.items()}
                data["pbs"].pop("new_failed_tasks", None)
            data.pop("new_failed_tasks", None)
        return {
            "version": __version__,
            "now": time.time(),
            "updated": self.updated,
            "api_ok": self.api_ok,
            "poll": cfg.poll,
            "live_poll": cfg.live_poll if 0 < cfg.live_poll < cfg.poll else None,
            "limits": {
                "storage_warn_percent": cfg.storage_warn_percent,
                "disk_temp_warn": cfg.disk_temp_warn,
                "ssd_temp_warn": cfg.ssd_temp_warn,
                "cpu_temp_warn": cfg.cpu_temp_warn,
                "backup_max_age_hours": cfg.backup_max_age_hours,
                "cert_warn_days": cfg.cert_warn_days,
                "pressure_warn": cfg.pressure_warn,
                "disk_wear_warn": cfg.disk_wear_warn,
                "fan_stop_warn": cfg.fan_stop_warn,
            },
            "snapshot": data,
            "events": list(self.events),
            "not_configured": self.not_configured,
            "update": asdict(self.updates.latest) if self.updates and self.updates.latest else None,
        }

    def history_bytes(self) -> bytes:
        """Chart data, read by the page once a minute (kept out of /api/state, which it reads every few seconds)."""
        if self._history_dirty:
            data = {
                "step": HISTORY_STEP,
                "nodes": {name: [list(p) for p in h] for name, h in self.history.items()},
                "guests": {vmid: [list(p) for p in h] for vmid, h in self.guest_history.items()},
            }
            self._history = json.dumps(data, separators=(",", ":")).encode()
            self._history_dirty = False
        return self._history

    def state_bytes(self) -> bytes:
        latest = self.updates.latest if self.updates else None
        if latest is not self._shown_update:  # a release check finished: the banner changes
            self._shown_update, self._dirty = latest, True
        if self._dirty:
            self._state = json.dumps(self.state(), separators=(",", ":"), default=str).encode()
            self._dirty = False
        return self._state

    # ---- sign-in -------------------------------------------------------------------------------------

    def needs_password(self) -> bool:
        """First start: no password and no single sign-on yet. The page asks for one (with the setup code)."""
        return not (self.cfg.web_password or self.cfg.web_password_hash or self.oidc)

    def _check_password(self, password: str) -> bool:
        if self.cfg.web_password_hash:
            return verify_password(password, self.cfg.web_password_hash)
        if self.cfg.web_password:
            return hmac.compare_digest(password.encode(), self.cfg.web_password.encode())
        return False

    def _basic_user(self, request: web.Request) -> str | None:
        """HTTP basic auth, for scripts (curl -u admin:...). Checked hashes are remembered for a while."""
        header = request.headers.get("Authorization", "")
        if not header.startswith("Basic ") or not (self.cfg.web_password or self.cfg.web_password_hash):
            return None
        key = hashlib.sha256(header.encode()).hexdigest()
        if self._basic_ok.get(key, 0) > time.time():
            return self.cfg.web_username
        if self._limited(request):
            return None
        try:
            user, _, password = base64.b64decode(header[6:], validate=True).decode().partition(":")
        except (ValueError, UnicodeDecodeError):
            return None
        if hmac.compare_digest(user.encode(), self.cfg.web_username.encode()) and self._check_password(password):
            if len(self._basic_ok) > 1000:
                self._basic_ok.clear()
            self._basic_ok[key] = time.time() + 600
            return self.cfg.web_username
        self._failed(request)
        return None

    def _user(self, request: web.Request) -> str | None:
        sid = request.cookies.get(SESSION_COOKIE)
        if sid:
            s = self.sessions.get(sid)
            if s and s.expires > time.time():
                return s.user
            self.sessions.pop(sid, None)
            if self.oidc:
                so = self.oidc.session(sid)
                if so:
                    return so.user
        return self._basic_user(request)

    def _from_proxy(self, request: web.Request) -> bool:
        trusted = {p.strip() for p in self.cfg.web_trusted_proxies.split(",") if p.strip()}
        return bool(request.remote and request.remote in trusted)

    def _client(self, request: web.Request) -> str:
        """Who is asking: behind a trusted proxy the address it saw (the last X-Forwarded-For entry)."""
        if self._from_proxy(request):
            forwarded = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
            if forwarded:
                return forwarded
        return request.remote or "?"

    def _same_site(self, request: web.Request, origin: str) -> bool:
        """The Origin of a change is this page: the address it was opened at, directly or through a proxy."""
        netloc = urlsplit(origin).netloc
        hosts = {request.host}
        if self.cfg.web_public_url:
            hosts.add(urlsplit(self.cfg.web_public_url).netloc)
        if self._from_proxy(request) and request.headers.get("X-Forwarded-Host"):
            hosts.add(request.headers["X-Forwarded-Host"].split(",")[0].strip())
        return netloc in hosts

    def _limited(self, request: web.Request) -> bool:
        """Five wrong passwords or setup codes from one address: it waits LOCK_SECONDS."""
        count, since = self._failures.get(self._client(request), (0, 0.0))
        return count >= MAX_FAILURES and time.time() - since < LOCK_SECONDS

    def _failed(self, request: web.Request) -> None:
        now = time.time()
        if len(self._failures) > 10000:
            self._failures.clear()
        count, since = self._failures.get(self._client(request), (0, now))
        if now - since >= LOCK_SECONDS:
            count, since = 0, now
        self._failures[self._client(request)] = (count + 1, since)
        log.warning("Web dashboard: wrong password or setup code from %s", self._client(request))

    def _new_session(self, user: str) -> str:
        now = time.time()
        for sid in [k for k, v in self.sessions.items() if v.expires <= now]:
            del self.sessions[sid]
        while len(self.sessions) >= 500:
            self.sessions.pop(next(iter(self.sessions)))
        sid = secrets.token_urlsafe(32)
        self.sessions[sid] = Session(user, [], now + self.cfg.web_session_hours * 3600)
        return sid

    def _cookie(self, resp: web.StreamResponse, name: str, value: str, max_age: int, request: web.Request | None = None) -> None:
        secure = (self.oidc.secure_cookies if self.oidc else False) or bool(request is not None and request.secure)
        resp.set_cookie(name, value, max_age=max_age, path="/", httponly=True, samesite="Lax", secure=secure)

    def _save(self, changes: dict) -> Config:
        """Check and write settings changes; returns the new settings (in use after the restart)."""
        new, file_values = apply(self.cfg, changes, self.config_path)
        save(file_values, self.config_path)
        return new

    def _restart_soon(self) -> None:
        asyncio.get_running_loop().call_later(RESTART_DELAY, self.restart)

    def _reexec(self) -> None:
        log.info("Settings changed: restarting")
        self._keep_sessions()
        logging.shutdown()
        # orig_argv: the command exactly as started (also "python -m proxmox2mqtt run").
        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])

    def _sessions_file(self) -> Path:
        return self.config_path.parent / ".sessions.json"

    def _keep_sessions(self) -> None:
        """Password sign-ins survive the restart after a save (the file is read and removed at start)."""
        now = time.time()
        keep = {sid: [s.user, s.expires] for sid, s in self.sessions.items() if s.expires > now}
        if not keep or not self._has_password():
            return
        data = {"pw": self._password_tag(), "at": now, "sessions": keep}
        try:
            fd = os.open(self._sessions_file(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(data, fh)
        except OSError as exc:
            log.debug("Sign-ins not kept over the restart: %s", exc)

    def _password_tag(self) -> str:
        return hashlib.sha256((self.cfg.web_password_hash or self.cfg.web_password).encode()).hexdigest()

    def _resume_sessions(self) -> None:
        """Only right after our own restart (2 minutes), and only while the password is the same one."""
        path = self._sessions_file()
        try:
            text = path.read_text()
        except OSError:
            return
        with contextlib.suppress(OSError):
            path.unlink()
        try:
            data = json.loads(text)
        except ValueError:
            return
        now = time.time()
        if (not self._has_password() or not isinstance(data, dict) or not isinstance(data.get("sessions"), dict)
                or not isinstance(data.get("at"), (int, float)) or not 0 <= now - data["at"] < 120
                or not hmac.compare_digest(str(data.get("pw", "")), self._password_tag())):
            return
        for sid, value in list(data["sessions"].items())[:500]:
            if isinstance(sid, str) and isinstance(value, list) and len(value) == 2 and isinstance(value[1], (int, float)) and value[1] > now:
                self.sessions[sid] = Session(str(value[0]), [], float(value[1]))

    def app(self) -> web.Application:
        @web.middleware
        async def guard(request: web.Request, handler):
            path = request.path
            if request.method not in ("GET", "HEAD"):
                # Changes only from this page: a cross-site form cannot set this header, and a cross-site
                # fetch with it needs a CORS preflight that this server never answers.
                origin = request.headers.get("Origin")
                if request.headers.get("X-Requested-With") != "proxmox2mqtt" or (origin and not self._same_site(request, origin)):
                    resp = web.json_response({"error": "refused: not sent by the dashboard page"}, status=403)
                    resp.headers.update(HEADERS)
                    return resp
            if path in FILES or path in OPEN_PATHS:
                request["user"] = None
                resp = await handler(request)
            else:
                user = self._user(request)
                if user is None:
                    mode = "setup" if self.needs_password() else "sso" if self.oidc and not self._has_password() else "login"
                    resp = web.json_response({"error": "sign-in required", "login": mode}, status=401, headers={"X-Login": mode})
                else:
                    request["user"] = user
                    resp = await handler(request)
            resp.headers.update(HEADERS)
            return resp

        async def static(request: web.Request) -> web.Response:
            _, kind = FILES[request.path]
            return web.Response(body=self._files[request.path], content_type=kind, charset="utf-8")

        async def session_info(request: web.Request) -> web.Response:
            user = self._user(request)
            return web.json_response({
                "user": user, "setup": self.needs_password(), "sso": bool(self.oidc), "password": self._has_password(),
                "configured": self.not_configured is None, "version": __version__,
                "logout": bool(user and request.cookies.get(SESSION_COOKIE)), "password_locked": self._password_locked(),
            })

        async def setup(request: web.Request) -> web.Response:
            if not self.needs_password():
                return web.json_response({"error": "a password is already set"}, status=409)
            if self._limited(request):
                return web.json_response({"error": f"too many wrong codes: wait {LOCK_SECONDS // 60} minutes"}, status=429)
            body = await _json(request)
            code = str(body.get("code", "")).strip().upper().replace(" ", "")
            password = str(body.get("password", ""))
            if not self.setup_code or not hmac.compare_digest(code.replace("-", ""), self.setup_code.replace("-", "")):
                self._failed(request)
                return web.json_response({"error": "wrong setup code: it is in the service log (journalctl -u proxmox2mqtt)"}, status=403)
            if len(password) < MIN_PASSWORD:
                return web.json_response({"error": f"the password needs at least {MIN_PASSWORD} characters"}, status=400)
            try:
                self.cfg = self._save_password(password)
            except (ConfigError, OSError) as exc:
                return web.json_response({"error": f"could not save: {exc}"}, status=500)
            self.setup_code = None
            log.info("Web dashboard: the admin password was set")
            resp = web.json_response({"ok": True})
            self._cookie(resp, SESSION_COOKIE, self._new_session(self.cfg.web_username), self.cfg.web_session_hours * 3600, request)
            return resp

        async def login_password(request: web.Request) -> web.Response:
            if not self._has_password():
                return web.json_response({"error": "no password is set"}, status=409)
            if self._limited(request):
                return web.json_response({"error": f"too many wrong passwords: wait {LOCK_SECONDS // 60} minutes"}, status=429)
            body = await _json(request)
            if not self._check_password(str(body.get("password", ""))):
                self._failed(request)
                return web.json_response({"error": "wrong password"}, status=403)
            self._failures.pop(self._client(request), None)
            resp = web.json_response({"ok": True})
            self._cookie(resp, SESSION_COOKIE, self._new_session(self.cfg.web_username), self.cfg.web_session_hours * 3600, request)
            return resp

        async def change_password(request: web.Request) -> web.Response:
            if self._password_locked():
                return web.json_response({"error": "the password is set by an environment variable"}, status=409)
            if self._limited(request):
                return web.json_response({"error": f"too many wrong passwords: wait {LOCK_SECONDS // 60} minutes"}, status=429)
            body = await _json(request)
            if self._has_password() and not self._check_password(str(body.get("current", ""))):
                self._failed(request)
                return web.json_response({"error": "the current password is wrong"}, status=403)
            new = str(body.get("new", ""))
            if len(new) < MIN_PASSWORD:
                return web.json_response({"error": f"the password needs at least {MIN_PASSWORD} characters"}, status=400)
            try:
                self.cfg = self._save_password(new)
            except (ConfigError, OSError) as exc:
                return web.json_response({"error": f"could not save: {exc}"}, status=500)
            self._basic_ok.clear()
            self._failures.pop(self._client(request), None)
            keep = request.cookies.get(SESSION_COOKIE)
            for sid in [k for k in self.sessions if k != keep]:  # other browsers sign in again
                del self.sessions[sid]
            log.info("Web dashboard: the admin password was changed")
            return web.json_response({"ok": True})

        async def get_settings(request: web.Request) -> web.Response:
            data = describe(self.cfg) | {"file": str(self.config_path), "not_configured": self.not_configured}
            return web.json_response(data)

        async def post_settings(request: web.Request) -> web.Response:
            body = await _json(request)
            changes = body.get("changes")
            if not isinstance(changes, dict) or not changes:
                return web.json_response({"error": "nothing to save"}, status=400)
            try:
                self._save(changes)
            except ConfigError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except OSError as exc:
                return web.json_response({"error": f"could not write {self.config_path}: {exc}"}, status=500)
            log.info("Web dashboard: %s changed %s", request["user"], ", ".join(sorted(changes)))
            self._restart_soon()
            return web.json_response({"ok": True, "restarting": True})

        async def login(request: web.Request) -> web.Response:
            if not self.oidc:
                raise web.HTTPNotFound()
            try:
                url, cookie, value = await self.oidc.start()
            except LoginError as exc:
                return self._login_failed(exc)
            resp = web.Response(status=302, headers={"Location": url})
            # Sign-ins started but never finished leave a cookie each (for LOGIN_SECONDS): clear them before
            # they make the browser's Cookie header too big for the server.
            old = [name for name in request.cookies if name.startswith(LOGIN_COOKIE)]
            if len(old) >= MAX_LOGIN_COOKIES:
                for name in old:
                    resp.del_cookie(name, path="/")
            self._cookie(resp, cookie, value, LOGIN_SECONDS, request)
            return resp

        async def callback(request: web.Request) -> web.Response:
            if not self.oidc:
                raise web.HTTPNotFound()
            try:
                sid = await self.oidc.finish(dict(request.query), dict(request.cookies))
            except LoginError as exc:
                resp = self._login_failed(exc)
            else:
                resp = web.Response(status=302, headers={"Location": self.oidc.public_url + "/"})
                self._cookie(resp, SESSION_COOKIE, sid, self.cfg.web_session_hours * 3600, request)
            # This sign-in is over, whichever way: drop its cookie (only its own: another tab may be signing in).
            resp.del_cookie(login_cookie_name(request.query.get("state", "")), path="/")
            return resp

        async def logout(request: web.Request) -> web.Response:
            sid = request.cookies.get(SESSION_COOKIE)
            if sid and sid in self.sessions:
                del self.sessions[sid]
                where = "./"
            elif self.oidc:
                where = self.oidc.end(sid)
            else:
                where = "./"
            resp = web.Response(status=302, headers={"Location": where})
            resp.del_cookie(SESSION_COOKIE, path="/")
            return resp

        async def api_state(request: web.Request) -> web.Response:
            return _compressed(request, self.state_bytes())

        async def api_history(request: web.Request) -> web.Response:
            return _compressed(request, self.history_bytes())

        async def healthz(request: web.Request) -> web.Response:
            return web.Response(text="ok")

        app = web.Application(middlewares=[guard], client_max_size=64 * 1024)
        for path in FILES:
            app.router.add_get(path, static)
        app.router.add_get("/api/state", api_state)
        app.router.add_get("/api/history", api_history)
        app.router.add_get("/api/session", session_info)
        app.router.add_post("/api/setup", setup)
        app.router.add_post("/api/login", login_password)
        app.router.add_post("/api/password", change_password)
        app.router.add_get("/api/settings", get_settings)
        app.router.add_post("/api/settings", post_settings)
        app.router.add_get("/healthz", healthz)
        app.router.add_get("/auth/login", login)
        app.router.add_get("/auth/callback", callback)
        app.router.add_get("/auth/logout", logout)
        if self.oidc:
            oidc = self.oidc

            async def close_oidc(_app: web.Application) -> None:
                await oidc.close()

            app.on_cleanup.append(close_oidc)
        return app

    def _password_locked(self) -> bool:
        """The password comes from the environment: the page cannot change it."""
        env = from_env()
        return "web_password_hash" in env or ("web_password" in env and bool(self.cfg.web_password))

    def _has_password(self) -> bool:
        return bool(self.cfg.web_password or self.cfg.web_password_hash)

    def _save_password(self, password: str) -> Config:
        """Store the new password as a hash (and drop an old plain one). Not a restart: in use at once."""
        changes: dict[str, object] = {"web_password_hash": hash_password(password)}
        if "web_password" not in from_env():
            changes["web_password"] = ""  # the hash replaces an old plain password in the file
        new, file_values = apply(self.cfg, changes, self.config_path, internal=True, check=False)
        save(file_values, self.config_path)
        return new

    def _login_failed(self, exc: LoginError) -> web.Response:
        again = self.oidc.public_url + "/" if self.oidc else "/"
        return web.Response(status=exc.status, text=f"Sign-in failed: {exc}\n\nOpen {again} to try again.\n")

    async def run(self) -> None:
        runner = web.AppRunner(self.app(), access_log=None)
        await runner.setup()
        try:
            while True:
                try:
                    site = web.TCPSite(runner, self.cfg.web_host, self.cfg.web_port)
                    await site.start()
                    break
                except OSError as exc:  # port taken: keep monitoring, try again later
                    log.error("Web dashboard cannot listen on %s:%s: %s; retrying in %ss", self.cfg.web_host, self.cfg.web_port, exc, RETRY_SECONDS)
                    await asyncio.sleep(RETRY_SECONDS)
            where = "localhost" if self.cfg.web_host in ("0.0.0.0", "::", "") else self.cfg.web_host
            login = "single sign-on" + (" or password" if self._has_password() else "") if self.oidc else "password"
            log.info("Web dashboard on http://%s:%s/ (%s)", where, self.cfg.web_port, login)
            if self.setup_code:
                log.warning("First start: open the dashboard, enter the setup code %s and choose the admin password", self.setup_code)
            if self.oidc and not (self.oidc.allowed_users or self.oidc.allowed_groups):
                log.warning("Single sign-on lets in everyone the provider accepts: limit it there, or set web_oidc_allowed_users / _groups")
            if self.updates:
                await self.updates.run()  # runs for good (it only sleeps between checks)
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()
