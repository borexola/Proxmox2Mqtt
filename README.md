# Proxmox2Mqtt

A small, **read-only** monitor for Proxmox VE and Proxmox Backup Server. It watches the host, every VM and
container, storage, disks, backups and hardware sensors, shows them on its own web page, and sends them to
MQTT so Home Assistant picks everything up automatically.

![Overview](docs/images/overview-dark.png)

## Why

- **Read-only by design.** It uses an API token with audit privileges only and refuses to run with anything
  more. Nothing it does can change your servers.
- **Everything in one place**: node load, memory, pressure and temperatures, guests and their file systems,
  storages, ZFS and thin pools, SMART and wear, backups and their verification, PBS datastores and jobs,
  failed tasks, services, certificates and updates. See [what it watches](docs/what-it-watches.md).
- **Tells you what's wrong**: a list of current problems on top, and notifications (to Home Assistant, or
  on the page) when something fails, fills up, gets hot or stops being backed up.
- **Light**: one Python process using about 50 to 60 MB of memory, in a 512 MB container.

| | |
| --- | --- |
| ![VMs and containers](docs/images/guests.png) | ![Backups](docs/images/backups.png) |
| ![Hardware](docs/images/hardware.png) | ![Settings](docs/images/settings.png) |

## Quick start

On the Proxmox VE host, as root. Download `proxmox2mqtt.tar.gz` and `create-ct.sh` from the
[latest release](../../releases/latest), then:

```bash
bash create-ct.sh proxmox2mqtt.tar.gz
```

It creates a read-only API token (role `PVEAuditor`), a small Debian container with Proxmox2Mqtt in it,
and prints the page's address with a one-time **setup code**. Open the address, enter the code and choose
your password. Proxmox VE is already connected; add Proxmox Backup Server and MQTT under **Settings**.

Options such as `CTID=240 STORAGE=local-zfs BRIDGE=vmbr1 bash create-ct.sh ...` are listed at the top of
the script. To install by hand, in a VM or on another machine, see [docs/install.md](docs/install.md).

## Documentation

- [Install](docs/install.md): manual steps, PBS token, upgrades
- [Web page and settings](docs/configuration.md): sign-in, settings, single sign-on (authentik, Keycloak), reverse proxy
- [Home Assistant and MQTT](docs/home-assistant.md): devices, notifications, topics
- [What it watches](docs/what-it-watches.md), and what it can't see
- [Development](docs/development.md)

## Security

The page is plain HTTP and meant for your LAN; put a reverse proxy with HTTPS in front if it goes further.
Secrets never reach the browser. Report vulnerabilities privately: see [SECURITY.md](SECURITY.md).

## License

Free for personal and other noncommercial use: [PolyForm Noncommercial 1.0.0](LICENSE). Commercial use needs
a separate license from the authors.
