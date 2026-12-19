"""A fake Proxmox VE (or PBS) API over HTTPS for end-to-end runs (not a pytest test).

  python tests/e2e/fake_pve.py CERT KEY PORT [pve|pbs]

Serves the answers from tests/fakes.py, with "now" moved to the real clock. GET only: any other
method is answered 405 and recorded, so a run can show the monitor never tried to write.
Local controls (no auth): POST /_ctl/stop-220 stops CT 220, GET /_ctl/writes lists write attempts.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests import fakes  # noqa: E402

KIND = sys.argv[4] if len(sys.argv) > 4 else "pve"
TOKEN = "PVEAPIToken=monitor@pve!sm=secret" if KIND == "pve" else "PBSAPIToken=monitor@pbs!sm:secret"
SHIFT = int(time.time()) - fakes.NOW


def shifted(data):
    """Move the fixtures' timestamps (around fakes.NOW) to the real clock."""
    obj = json.loads(json.dumps(data))

    def walk(o):
        if isinstance(o, dict):
            return {k: (v + SHIFT if isinstance(v, int) and abs(v - fakes.NOW) < 3 * 365 * 86400 else walk(v)) for k, v in o.items()}
        if isinstance(o, list):
            return [walk(x) for x in o]
        return o

    return walk(obj)


api = fakes.FakeApi() if KIND == "pve" else fakes.FakePbs()
writes: list[str] = []


async def handle(req: web.Request) -> web.Response:
    path = req.path_qs
    if path == "/_ctl/stop-220":
        api.resource("lxc/220")["status"] = "stopped"
        return web.json_response({"ok": True})
    if path == "/_ctl/writes":
        return web.json_response(writes)
    if req.method != "GET":
        writes.append(f"{req.method} {path}")
        return web.Response(status=405)
    if req.headers.get("Authorization") != TOKEN:
        return web.Response(status=401)
    rel = path.removeprefix("/api2/json")
    if KIND == "pbs" and rel.startswith("/nodes/localhost/tasks"):
        return web.json_response({"data": []})
    if rel not in api.data:
        return web.Response(status=404)
    return web.json_response({"data": shifted(api.data[rel])})


def main() -> None:
    import ssl

    cert, key, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(cert, key)
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    web.run_app(app, host="127.0.0.1", port=port, ssl_context=ctx, print=None)


if __name__ == "__main__":
    main()
