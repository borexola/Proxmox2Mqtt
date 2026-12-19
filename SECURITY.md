# Security Policy

## Supported versions

Security fixes go into the newest release only. Please update to the latest release before reporting.

## Reporting a vulnerability

Please do not open a public issue for a security problem. Report it privately on GitHub instead:
this repository's **Security** tab, **Report a vulnerability**.

It helps to include:

- the version (bottom of the web page's sidebar, or `proxmox2mqtt --version`)
- how it is installed (container made by `create-ct.sh`, by hand, VM, other machine)
- whether single sign-on is used, and whether the page is reachable from outside your LAN
- the steps to reproduce it and what an attacker gains

## What to expect

Proxmox2Mqtt is maintained in spare time. You should get a reply within 30 days. A confirmed problem is
fixed in a new release, and the release notes credit you unless you ask otherwise. Please give the fix
time to ship before publishing details.

## Design choices (not vulnerabilities)

- The web page is plain HTTP. Use a reverse proxy with HTTPS if it leaves your LAN.
- Until the first password is set, whoever has the setup code from the service log can set it.
- The settings file holds the API token secrets; it is readable by the service user only.
