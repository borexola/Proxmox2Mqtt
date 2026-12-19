# Install in an LXC container

Commands run in the Proxmox host shell as root. Pick a free container ID; 230 is used below.

Shortcut: steps 2 to 4 can be done by `deploy/create-ct.sh` (see the README). This page is the manual way.

1. Create the read-only user and token. The token secret is shown once: keep it for step 4.

   ```bash
   pveum user add monitor@pve --comment "Proxmox2Mqtt, read-only"
   pveum user token add monitor@pve proxmox2mqtt --privsep 1
   pveum acl modify / --users monitor@pve --tokens 'monitor@pve!proxmox2mqtt' --roles PVEAuditor
   ```

   The role goes to the user and to the token: a token can never do more than its user, so a role given
   to the token alone leaves it with no rights at all.

   Check: `pveum user token permissions monitor@pve proxmox2mqtt` lists `*.Audit` privileges, and nothing
   else. The monitor refuses to run with a token that holds any other privilege.

   VM file systems are read through the guest agent, and Proxmox VE 9 needs the `VM.GuestAgent.Audit`
   privilege for that. PVEAuditor includes it (checked on 9.2: it is in the list above). Do not add a
   second role on a deeper path such as `/vms`: in Proxmox an ACL on a deeper path replaces what the user
   inherits from `/` there, so the token would lose `VM.Audit` and no longer see the guests. If a role is
   ever needed, add it on `/` next to PVEAuditor (`--roles PVEAuditor,<role>`).

   On Proxmox VE 8, reading the agent needs `VM.Monitor`, which can change things, so the monitor refuses
   such a token. VM file systems are then not available.

   **Proxmox Backup Server** (optional): create a read-only token there too, in the PBS shell. The secret is shown once.

   ```bash
   proxmox-backup-manager user create monitor@pbs --comment "Proxmox2Mqtt, read-only"
   proxmox-backup-manager user generate-token monitor@pbs proxmox2mqtt
   proxmox-backup-manager acl update / Audit --auth-id monitor@pbs
   proxmox-backup-manager acl update / Audit --auth-id 'monitor@pbs!proxmox2mqtt'
   ```

   As on Proxmox VE, the role goes to the user and to the token. The `Audit` role does not show sync jobs
   that use a remote, or tape backup jobs. If you have those, also give `RemoteAudit` on `/remote` or
   `TapeAudit` on `/tape`, the same way (both are read-only).

   Its certificate fingerprint, for the installer: `proxmox-backup-manager cert info`.

2. Create a small unprivileged Debian container. Take the `amd64` template: the list also has `arm64`
   ones, which fail to start on a PC with "Exec format error".

   ```bash
   pveam update
   TEMPLATE=$(pveam available --section system | awk '/debian-13-standard_.*_amd64/ {print $2}' | sort -V | tail -1)
   pveam download local "$TEMPLATE"
   pct create 230 "local:vztmpl/$TEMPLATE" --arch amd64 --hostname proxmox2mqtt \
     --unprivileged 1 --features nesting=1 --cores 1 --memory 512 --swap 256 \
     --rootfs local-lvm:4 --net0 name=eth0,bridge=vmbr0,ip=dhcp,firewall=1 --onboot 1 --start 1
   ```

3. Copy in the program and Proxmox's CA certificate. The CA certificate is public, not a secret.

   ```bash
   pct exec 230 -- mkdir -p /root/proxmox2mqtt /etc/proxmox2mqtt
   pct push 230 /root/proxmox2mqtt.tar.gz /root/proxmox2mqtt.tar.gz
   pct exec 230 -- tar -xzf /root/proxmox2mqtt.tar.gz -C /root/proxmox2mqtt
   pct push 230 /etc/pve/pve-root-ca.pem /etc/proxmox2mqtt/pve-root-ca.pem
   ```

   (Download `proxmox2mqtt.tar.gz` from the latest release to the host's `/root` first, or build it with `tools/package.sh`.)

4. Run the installer. By default it asks only for the web page's port, starts the service and prints the
   page's address and a one-time **setup code**. Open the page, enter the code, choose the admin password,
   and fill in the rest under **Settings**. (Choose 2 to answer every question in the terminal instead.)

   ```bash
   pct exec 230 -- bash -c 'bash /root/proxmox2mqtt/deploy/install.sh /root/proxmox2mqtt/proxmox2mqtt-*.whl'
   ```

   The setup code is also in the log: `pct exec 230 -- journalctl -u proxmox2mqtt | grep 'setup code'`.

Logs: `pct exec 230 -- journalctl -u proxmox2mqtt -n 50 --no-pager`.
Settings: the web page's **Settings**, or `/etc/proxmox2mqtt/config.toml` in the container followed by
`pct exec 230 -- systemctl restart proxmox2mqtt`. See [configuration.md](configuration.md).

## Upgrade

The dashboard shows a banner when a newer release is out (turn it off under **Settings → Other → Check for
new releases**). To upgrade, download the new `proxmox2mqtt.tar.gz` from the
project's [releases](../../../releases), push and extract it as in step 3 and run the
installer again as in step 4. It keeps the settings, and when the folder holds several versions it installs
the newest.
