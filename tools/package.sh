#!/usr/bin/env bash
# Builds dist/proxmox2mqtt.tar.gz: the wheel plus deploy/ (installer, service, example config).
set -euo pipefail
cd "$(dirname "$0")/.."
rm -rf dist/pkg && mkdir -p dist/pkg/deploy
uv build --wheel --out-dir dist/pkg >/dev/null 2>&1
rm -f dist/pkg/.gitignore
cp deploy/install.sh deploy/create-ct.sh deploy/proxmox2mqtt.service deploy/config.example.toml dist/pkg/deploy/
tar -czf dist/proxmox2mqtt.tar.gz -C dist/pkg .
rm -rf dist/pkg
echo "dist/proxmox2mqtt.tar.gz"
tar -tzf dist/proxmox2mqtt.tar.gz
