# Development

```bash
uv venv .venv && uv pip install -p .venv -e '.[test]' ruff
.venv/bin/pytest -q && .venv/bin/ruff check .
tools/package.sh        # dist/proxmox2mqtt.tar.gz: wheel + deploy/
```

`tests/e2e/fake_pve.py` is a fake Proxmox API over HTTPS for end-to-end runs against a real broker.
