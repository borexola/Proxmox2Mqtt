# Home Assistant and MQTT

You need the MQTT integration and a broker. The Mosquitto add-on works: add a login for Proxmox2Mqtt
(a Home Assistant user, or one under the add-on's **Logins**) and enter it under **Settings → MQTT**. Devices then appear under Settings → Devices &
services → MQTT:

- "Proxmox pve" (node, services, network, host sensors, storages, thin pools, ZFS)
- one device per VM or container, and one per physical disk, linked to the node
- "Proxmox Backup Server pbs" (status, services, datastores, jobs, backup groups), when PBS is set up.
  While PBS does not answer, its entities are unavailable, except "Reachable".
- "Proxmox2Mqtt" (API connection, backup coverage, quorum and the **Notifications** event entity)

To get phone notifications, add this automation:

```yaml
trigger:
  - platform: mqtt
    topic: proxmox2mqtt/events
condition:
  - "{{ trigger.payload_json.severity in ['warning', 'critical'] }}"
action:
  - service: notify.mobile_app_your_phone
    data:
      title: "Proxmox: {{ trigger.payload_json.severity }}"
      message: "{{ trigger.payload_json.message }}"
```

## MQTT topics

| Topic | Retained | Payload |
| --- | --- | --- |
| `proxmox2mqtt/status` | yes | `online` / `offline` (last will) |
| `proxmox2mqtt/api` | yes | `online` / `offline`: did the last Proxmox read work |
| `proxmox2mqtt/node/<node>` | yes | JSON |
| `proxmox2mqtt/sensors/<node>` | yes | JSON `{sensor_key: value}` |
| `proxmox2mqtt/guest/<vmid>` | yes | JSON |
| `proxmox2mqtt/storage/<node>_<storage>` | yes | JSON |
| `proxmox2mqtt/disk/<node>_<serial>` | yes | JSON |
| `proxmox2mqtt/thinpool/<node>_<vg>_<lv>` | yes | JSON |
| `proxmox2mqtt/zfs/<node>_<pool>` | yes | JSON |
| `proxmox2mqtt/backups` | yes | JSON: backup jobs, guests without a job, quorum, failing replication |
| `proxmox2mqtt/pbs/<name>` | yes | JSON: PBS status, datastores, jobs |
| `proxmox2mqtt/events` | no | JSON `{event_type, severity, object, message, time, old, new}` |

When a guest, disk or storage disappears, its retained topics are removed. This also covers anything
that went away while the monitor was stopped. An entity whose value is missing for a while (a stopped
VM's file systems, a disk whose SMART report could not be read) stays, and shows "unknown".

The monitor sends no commands and accepts none. It subscribes to two topics only: Home Assistant's
`homeassistant/status`, to announce everything again after Home Assistant restarts, and its own
`proxmox2mqtt/status`, to say `online` again if the broker publishes the last will of an earlier
connection late. Notifications are sent with QoS 1.

It works without MQTT too: leave the broker empty to use only the web page.
