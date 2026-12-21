# Changelog

Releasing works by tagging `vX.Y.Z` (it must match `proxmox2mqtt/__init__.py`): the release workflow
tests, builds `proxmox2mqtt.tar.gz` and publishes it with this version's section below as the notes.

## Unreleased

### Added

- **Live host values** on the web page: every 2 s (`live_poll`) between the full reads, the node's CPU, memory and
  load, the host sensors, disk activity and, when the service runs on the Proxmox host itself, its network.
  MQTT keeps the normal rate, so Home Assistant's database does not grow faster. Guest values stay at about
  10 s, the rate at which Proxmox refreshes them.
- **Guest details**: click a VM or container card for a panel with CPU and memory charts, resources,
  filesystems, backups, snapshots and configuration (`#guests/<id>` links straight to it; Esc closes it).
- The small chart on each guest card shows the time, CPU and memory under the pointer.

### Fixed

- Storage cards (and their content chips) no longer swap places between refreshes: Proxmox returns its
  resources in a different order on every read, so nodes, guests, storages, disks and pools are now sorted.
- Guest cards keep their height between refreshes: the disk meter and the chart are always there (empty
  until known), the network and disk rates have a line each, and the footer has room for two rows of chips.

## 0.5.0

First public release, as Proxmox2Mqtt (formerly ServerMonitor). Free for personal and noncommercial
use (PolyForm Noncommercial 1.0.0).

### Added

- **Web page** with overview, VMs and containers, storage and disks, backups and PBS, hardware sensors and
  notifications; 1 h / 6 h / 24 h charts, dark and light themes, works on phones.
- **Settings on the page**: every setting with an explanation; secrets are never sent to the browser.
  Saving restarts the service. Settings from environment variables are shown locked.
- **First-start password**: the page asks for the setup code from the log and a new admin password,
  stored as a salted scrypt hash. Wrong passwords are limited per address.
- **Single sign-on** with OpenID Connect (authentik, Keycloak, ...), next to the password.
- **`create-ct.sh`**: one command on the Proxmox host creates the read-only token, the container and the install.
- The service starts even before it is configured, so the settings can be filled in on the page.
- The page uses the whole width of wide screens (it stopped at 1680 px).
- VMs & containers lists running guests first, and stopped ones below in their own section.
- SSDs and NVMe drives have their own temperature limit (`ssd_temp_warn`, 70 °C); 55 °C stays for hard drives.
- **New-release banner**: the server asks GitHub twice a day for the latest release (one plain request,
  nothing about the install is sent) and the page shows a banner with the release notes and how to update.
  It can be hidden per release, or turned off with `update_check = false`.
- Status is read every 10 s by default (was 30 s), the rate at which Proxmox refreshes it.
- Behind a reverse proxy: `web_trusted_proxies` makes wrong-password limits count the real client.
