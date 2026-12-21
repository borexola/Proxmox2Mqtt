# Web page and settings

`http://<container IP>:8090/`, served by the monitor itself (setting `[web] port`, 0 turns it off). Tabs:
overview with two-hour charts, VMs and containers, storage and disks, backups and PBS, hardware sensors,
and notifications since the monitor started. A list of what is wrong right now is shown on top.

- Read-only towards Proxmox: nothing on it changes your servers. The only thing it can change is its own
  settings file (**Settings**, and the password).
- **First start** (below): the page asks for the setup code from the service log and a new admin password
  (at least 8 characters). It is stored as a salted scrypt hash, never in plain text.
- Sign-in: the password (user `admin`), single sign-on (below), or both. Five wrong tries from one address
  lock it out for 5 minutes. Scripts can use HTTP basic auth (`curl -u admin:<password>`).
- It is plain HTTP: keep it on your LAN, or put a reverse proxy with HTTPS in front.
- It loads nothing from the internet, and the page never contains the token secrets or passwords.
- `GET /api/state` returns the same data as JSON; `GET /healthz` answers `ok` without a login.

It works without MQTT: leave the MQTT broker empty to use only the dashboard.

<img src="images/first-start.png" alt="First start" width="420">

## Behind a reverse proxy (HTTPS)

Point the proxy at `http://<container>:8090/`, then under **Settings → Web dashboard** set:

- **Public URL** to the address people open (for example `https://proxmox2mqtt.example.com`), so the
  page's sign-in and settings requests are accepted when the proxy rewrites the Host header;
- **Trusted reverse proxies** to the proxy's IP address, so wrong-password limits count the real visitor
  (from `X-Forwarded-For`) instead of locking everyone out at once.

Cookies are marked Secure when the public URL is https.

## Settings on the page

**Settings** (bottom of the sidebar) shows every setting with a short explanation. Secrets (token secrets,
the MQTT password, the client secret) are never sent to the browser: the field shows whether one is set,
and leaving it empty keeps it. **Save and restart** writes `/etc/proxmox2mqtt/config.toml` and restarts
the service, which takes a few seconds; the page reloads by itself.

Settings given as environment variables (`PROXMOX2MQTT_<NAME>`, for example `PROXMOX2MQTT_MQTT_HOST`)
win over the file and are shown locked.

## How often values change

- `poll` (10 s, at least 5): the full read. Everything, including what goes to MQTT. Proxmox itself refreshes
  guest values about every 10 s, so a lower value mostly repeats them.
- `live_poll` (2 s, 0 = off): quick reads in between, for the web page only: each node's CPU, memory and load,
  and the host sensors and disk activity. The host's network is counted live only when the service runs on
  the Proxmox host itself; in a container it stays Proxmox's 1-minute average.
- `slow_poll`, `backup_poll`, `disk_poll`: guest details, backups, SMART; slow on purpose.

## New-release check

Twice a day the service asks the GitHub API for this project's latest release, so the page can show a
banner when a newer one is out. It is one plain HTTPS request: GitHub sees the server's IP address, as with
any request, and nothing about the install is sent. Nothing is ever installed by itself. Turn it off under
**Settings → Other** or with `update_check = false` (`PROXMOX2MQTT_UPDATE_CHECK=false`).

## Settings file

`/etc/proxmox2mqtt/config.toml`; every option with its default is in
[`deploy/config.example.toml`](../deploy/config.example.toml). Top-level keys plus the sections `[pve]`, `[pbs]`,
`[mqtt]` and `[web]`; `[mqtt] host` is the same setting as the environment variable `PROXMOX2MQTT_MQTT_HOST`.

## Single sign-on (authentik, Keycloak, any OpenID Connect provider)

The dashboard can send people to authentik (or any OpenID Connect provider) to sign in, and back.

1. In authentik: **Applications → Applications → Create with provider**. Name `Proxmox2Mqtt`, slug
   `proxmox2mqtt`; provider type **OAuth2/OpenID Connect**; authorization flow
   `default-provider-authorization-implicit-consent`; client type **Confidential**; redirect URI
   (strict) `<public_url>/auth/callback`, e.g. `http://192.0.2.10:8090/auth/callback`. Keep the client ID
   and secret.
2. Limit who may sign in: on the application's **Policy / Group / User Bindings** tab, bind your user or
   a group. Without any binding, authentik lets every user in. `oidc_allowed_users` /
   `oidc_allowed_groups` below check it a second time.
3. On the page, **Settings → Web dashboard** (or in the file, under `[web]`):

   ```toml
   public_url = "http://192.0.2.10:8090"
   oidc_issuer = "https://auth.example.com/application/o/proxmox2mqtt/"
   oidc_client_id = "<client id>"
   oidc_client_secret = "<client secret>"
   oidc_allowed_users = "<your authentik username>"   # usernames only: e-mails are not unique in authentik
   ```

   After saving, the log says `Web dashboard on ... (single sign-on ...)`.

How it works: authorization code flow with PKCE; the sign-in is tied to the browser that started it; the
ID token's issuer, audience, expiry and nonce are checked; sessions are kept in memory (sign in again
after a restart), last `session_hours`, and cookies are HttpOnly, SameSite=Lax, and Secure when
`public_url` is https. **Sign out** (bottom left) also ends the authentik session. The password, if set,
keeps working for scripts and when authentik is down. The container needs to reach authentik's address.
