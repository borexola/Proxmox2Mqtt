"""New-release check: asks GitHub for the latest release, at most every CHECK_SECONDS, for the page's banner.

One plain HTTPS GET to the GitHub API, nothing about this install is sent (GitHub sees the IP address, as
with any request). Off with update_check = false. It never installs anything: the page only shows a link.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

import aiohttp

from . import __version__

log = logging.getLogger(__name__)

REPOSITORY = "borexola/Proxmox2Mqtt"
LATEST_URL = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
CHECK_SECONDS = 12 * 3600
RETRY_SECONDS = 3600
VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def parse(version: str) -> tuple[int, int, int] | None:
    m = VERSION.match(version.strip())
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def newer(latest: str, current: str = __version__) -> bool:
    a, b = parse(latest), parse(current)
    return bool(a and b and a > b)


@dataclass
class Release:
    version: str
    url: str
    published: str | None = None
    howto: str = f"https://github.com/{REPOSITORY}/blob/main/docs/install.md#upgrade"


class UpdateChecker:
    def __init__(self, url: str = LATEST_URL) -> None:
        self.url = url
        self.latest: Release | None = None  # set only when it is newer than this program

    async def check(self, session: aiohttp.ClientSession) -> None:
        headers = {"Accept": "application/vnd.github+json", "User-Agent": f"proxmox2mqtt/{__version__}"}
        async with session.get(self.url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status == 404:  # no release published yet
                self.latest = None
                return
            resp.raise_for_status()
            data = await resp.json()
        tag = str(data.get("tag_name") or "")
        url = str(data.get("html_url") or "")
        if data.get("draft") or data.get("prerelease") or not parse(tag):
            return
        if not url.startswith(f"https://github.com/{REPOSITORY}/"):  # only ever link to this repository
            url = f"https://github.com/{REPOSITORY}/releases"
        self.latest = Release(tag.lstrip("v"), url, data.get("published_at")) if newer(tag) else None
        if self.latest:
            log.info("A new release is available: %s (%s)", self.latest.version, self.latest.url)

    async def run(self) -> None:
        async with aiohttp.ClientSession() as session:
            while True:
                try:
                    await self.check(session)
                    wait = CHECK_SECONDS
                except Exception as exc:  # noqa: BLE001 (a failed check must never stop the dashboard)
                    log.debug("Release check failed: %s", exc)
                    wait = RETRY_SECONDS
                await asyncio.sleep(wait)
