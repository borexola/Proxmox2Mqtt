# What it watches

| Area | Values | Notifications |
| --- | --- | --- |
| Node | online, CPU, IO wait, load, memory, swap, root disk, network in/out, CPU/IO/memory pressure (Proxmox VE 9), boot time, PVE/kernel version, CPU model, boot mode, updates available, failed tasks (24 h), certificate expiry | goes offline or restarts; root disk filling up; waiting on IO or memory over 50%; certificate expires within 14 days, again 3 days before, and when it has expired |
| Services | every Proxmox service's systemd state (pveproxy, pvedaemon, pvestatd, pve-cluster, pvescheduler, corosync, chrony, ...) | a running service stops or fails (critical for core services); a core service that is not running when the monitor starts. A service that is only reloading or restarting is not reported |
| Network | each NIC, bridge, bond and VLAN: up or down | goes down, comes back |
| Tasks | every finished task, from the cluster task list and each node's own list of failed tasks | a task fails or ends with warnings (a failed backup is critical). Console sessions (noVNC, SPICE, shell) are ignored |
| Cluster | quorum, replication jobs (only when present) | quorum lost; replication failing |
| Host sensors | CPU package (Intel and AMD), hottest and average core temperature; CPU frequency; CPU throttling counters; NVMe, SATA, board, RAM and NIC temperatures; fans; labelled voltages, power and current of every chip that reports them (boards, power supplies); ECC memory errors; PCIe error counters; missing disks of Linux software RAID (md); CPU package power (if readable); Intel iGPU busy %, frequency and power | CPU or drive hot; any other sensor within 10 °C of the critical limit its chip reports; a fan stops; CPU throttling (at most hourly); new memory errors; new uncorrected PCIe errors; a RAID array loses a disk |
| VMs and containers | running, status, CPU, memory, host memory (VMs), disk and swap (containers), network and disk I/O rates, CPU/IO/memory pressure, boot time, lock, QEMU state, start at boot, passed-through devices, snapshots and the oldest one's age; for VMs with the guest agent: each file system's use and the agent's state | started, stopped, restarted, moved, added, removed; stopped but set to start at boot (at start); paused by an I/O or internal error; waiting on CPU/IO/memory over 50%; a container's root disk or a VM's file system over the storage limit |
| Backups | each guest's newest backup (from every backup storage and from PBS, all namespaces), its verification, whether a backup job covers the guest; the number of backup jobs | newest backup older than 36 h; a guest no backup job covers; a backup that failed verification |
| Storage | every storage: problem, used %, free; LVM thin pools: data and metadata %; ZFS pools: health, used %, data errors, read/write/checksum errors of its devices | offline (also when the monitor starts); fills up (with hysteresis); thin pool data or metadata filling up; ZFS pool not ONLINE, with data errors, or with new device errors |
| Physical disks | SMART health, temperature, life left, power-on hours, reallocated/pending/uncorrectable sectors (SATA), media errors, critical warning and spare (NVMe), read and write rate, busy % | fails SMART; new bad sectors or media errors; hot; an SSD has used 90% of its rated life; disappears |
| Proxmox Backup Server | reachable, version, CPU, IO wait, load, memory, swap, root disk, updates available, services, failed tasks (24 h), backup groups with the newest backup of each (also hosts and guests Proxmox VE does not know); per datastore: used %, free, waiting for garbage collection, estimated full date, problem (error, not mounted, maintenance mode, corrupt chunks); per job (garbage collection, verify, prune, sync in both directions, tape backup): failed, last run | unreachable; a job fails or recovers; a task fails; a service fails; root disk filling up; a datastore error, unmounted or in maintenance mode; corrupt chunks found; full within 30 days; datastore filling up |
| The monitor | Proxmox API connection, notifications entity | API unreachable or back |

Notifications go to `proxmox2mqtt/events` and to the Home Assistant event entity "Notifications".

**Not covered, and why**
- **A GPU passed through to a VM** can't be seen from the host. Monitor it from inside the VM: on Windows,
  HASS.Agent with LibreHardwareMonitor publishes GPU load and temperature to the same broker.
- **Physical NIC link, speed and errors** are not visible from a container: it has its own network
  namespace. The API reports whether each interface is switched on, so a pulled cable may not show.
- **UPS, IPMI/BMC**: not read. A UPS can be added through NUT. A power supply shows up only when Linux
  has a sensor driver for it.
- **Inside containers and VMs**: only what Proxmox and the guest agent report, which covers VM file systems.
  Package updates inside guests are not covered.
- **System log, kernel messages, a restart needed after a kernel update**: the API gives the log only to a
  token with `Sys.Syslog`, which is not an audit privilege, and does not report a pending restart.
- **Proxmox Backup Server's certificate expiry**: its API gives certificate details only to `Sys.Modify`.
- **Verification of each backup on PBS**: read per guest through Proxmox VE's backup storages only. Verify
  jobs and failed verify tasks on PBS are watched.
- **Ceph, the HA manager, SDN, tape drives and changers, ZFS scrub age**: not read.

## Notes and limits

- **Sleeping hard drives**: reading disks and SMART every `disk_poll` (10 minutes) may wake drives that
  spin down. If yours do, raise `disk_poll` or set `smart_details = false`.
- **CPU package power**: newer kernels only let the host's root read RAPL, so in a container the sensor
  is usually missing. Everything else works in an unprivileged container.
- Several nodes: the API data covers every node. Host sensors belong to the node the monitor runs on
  (`sensors_node`).
- **Fans that stop on purpose** (a power supply or case fan that is off when it is cool) raise "fan
  stopped" at most once an hour. Set `fan_stop_warn = false` to switch that off.
- **Sensor limits**: a board, RAM or other temperature is compared with the critical limit its own chip
  reports, when that is between 40 and 125 °C. A sensor without such a limit is shown, not judged.
- **Host sensors in a container**: Proxmox shows a container only the CPUs it may use, so CPU frequency
  is read from the frequency policies, which cover every core.
- **Problems that already exist when the monitor starts** (a failed service, an offline storage, a
  degraded pool, a full disk, a failed verification) are reported once at start.
