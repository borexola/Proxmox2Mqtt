"""New-release check: version compare, what is shown, and that a failure never stops the loop."""

from __future__ import annotations

import contextlib

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from proxmox2mqtt import __version__
from proxmox2mqtt.updates import REPOSITORY, UpdateChecker, newer, parse


def test_versions():
    assert parse("v1.2.3") == (1, 2, 3) and parse("1.2") is None and parse("v1.2.3-rc1") is None
    assert newer("v9.0.0") and not newer(f"v{__version__}") and not newer("v0.0.1") and not newer("junk")
    assert newer("0.10.0", "0.9.9")


@contextlib.asynccontextmanager
async def checked(status=200, body=None):
    """An UpdateChecker that has asked a fake GitHub once."""
    async def latest(_):
        return web.json_response(body or {}, status=status)
    app = web.Application()
    app.router.add_get("/latest", latest)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        checker = UpdateChecker(str(server.make_url("/latest")))
        await checker.check(session)
        yield checker


@pytest.mark.parametrize(("body", "shown"), [
    ({"tag_name": "v99.0.0", "html_url": f"https://github.com/{REPOSITORY}/releases/tag/v99.0.0"}, "99.0.0"),
    ({"tag_name": f"v{__version__}", "html_url": f"https://github.com/{REPOSITORY}/x"}, None),
    ({"tag_name": "v99.0.0", "prerelease": True}, None),
    ({"tag_name": "v99.0.0", "draft": True}, None),
    ({"tag_name": "nightly"}, None),
])
async def test_check(body, shown):
    async with checked(body=body) as checker:
        assert (checker.latest.version if checker.latest else None) == shown


async def test_link_stays_on_this_repository():
    async with checked(body={"tag_name": "v99.0.0", "html_url": "https://evil.example.com/x"}) as checker:
        assert checker.latest.url == f"https://github.com/{REPOSITORY}/releases"


async def test_no_release_yet():
    async with checked(status=404) as checker:
        assert checker.latest is None


async def test_page_data_shows_the_release():
    import json

    from proxmox2mqtt.sinks.web import WebSink
    from proxmox2mqtt.updates import Release

    from .test_monitor import cfg

    sink = WebSink(cfg())
    assert json.loads(sink.state_bytes())["update"] is None
    sink.updates.latest = Release("99.0.0", f"https://github.com/{REPOSITORY}/releases/tag/v99.0.0")
    assert json.loads(sink.state_bytes())["update"]["version"] == "99.0.0"  # the cache is refreshed
    off = WebSink(cfg(update_check=False))
    assert off.updates is None and json.loads(off.state_bytes())["update"] is None
