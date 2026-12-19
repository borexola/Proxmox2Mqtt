"""TLS with Proxmox's own CA: its pve-root-ca.pem has no key usage extension, which Python 3.13 rejects by default."""

from __future__ import annotations

import shutil
import ssl
import subprocess
from pathlib import Path

import pytest
from aiohttp import ClientSession, web
from aiohttp.client_exceptions import ClientConnectorCertificateError

from proxmox2mqtt.proxmox import ca_context

pytestmark = pytest.mark.skipif(not shutil.which("openssl"), reason="needs the openssl command")


def _run(*args: str, cwd: Path) -> None:
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


def make_ca(d: Path, name: str) -> None:
    """A CA like Proxmox's: basicConstraints CA:TRUE, but no keyUsage."""
    (d / f"{name}.cnf").write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=Proxmox Virtual Environment\n"
        "[ext]\nbasicConstraints=critical,CA:TRUE\nsubjectKeyIdentifier=hash\n"
    )
    _run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30", "-keyout", f"{name}.key", "-out", f"{name}.pem",
         "-config", f"{name}.cnf", cwd=d)


def make_server_cert(d: Path, ca: str) -> None:
    (d / "ext.cnf").write_text("basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\n"
                               "extendedKeyUsage=serverAuth\nsubjectAltName=IP:127.0.0.1,DNS:localhost\n")
    _run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "server.key", "-out", "server.csr", "-subj", "/CN=pve", cwd=d)
    _run("x509", "-req", "-in", "server.csr", "-CA", f"{ca}.pem", "-CAkey", f"{ca}.key", "-CAcreateserial", "-days", "30",
         "-out", "server.pem", "-extfile", "ext.cnf", cwd=d)


async def _get(port: int, ctx: ssl.SSLContext) -> int:
    async with ClientSession() as s, s.get(f"https://127.0.0.1:{port}/", ssl=ctx) as r:
        return r.status


async def test_proxmox_ca_without_key_usage_is_accepted_and_others_are_not(tmp_path: Path):
    make_ca(tmp_path, "pve-root-ca")
    make_ca(tmp_path, "other-ca")
    make_server_cert(tmp_path, "pve-root-ca")
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server_ctx.load_cert_chain(tmp_path / "server.pem", tmp_path / "server.key")

    app = web.Application()
    app.router.add_get("/", lambda request: web.Response(text="ok"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server_ctx)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        assert await _get(port, ca_context(str(tmp_path / "pve-root-ca.pem"))) == 200
        # Still a real check: a certificate from another CA is refused.
        with pytest.raises(ClientConnectorCertificateError):
            await _get(port, ca_context(str(tmp_path / "other-ca.pem")))
        # The failure the owner hit, on Pythons that are strict by default (3.13+).
        if ssl.create_default_context().verify_flags & getattr(ssl, "VERIFY_X509_STRICT", 0):
            with pytest.raises(ClientConnectorCertificateError, match="key usage"):
                await _get(port, ssl.create_default_context(cafile=str(tmp_path / "pve-root-ca.pem")))
    finally:
        await runner.cleanup()
