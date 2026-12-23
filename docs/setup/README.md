# Setup guides

Not sure which installation fits? See [which installation to choose](choose-edition.md):
limits of the add-on and of your own machine, which AI assistants connect, and what the
external Claude connector needs (domain, A record, port 443, certificate, sign-in).

Home Assistant add-on (lite edition, in development): [home-assistant-addon.md](home-assistant-addon.md).

## A. Local access (default, most homes)

LAN or VPN only, personal tokens for Claude Desktop, Claude Code and other MCP clients.

1. [Docker Compose install](docker.md) – `docker compose up -d`, then connect Home
   Assistant in the browser (ADR 077).
2. [Local access](local-access.md) – trust the certificate, issue a token, connect the
   clients. The admin GUI uses a [Home Assistant account](ha-login.md).

Advanced: switch the sign-in of a running installation from Home Assistant to
[Entra ID](entra-app-registration.md) or back, with what happens to sessions, tokens and
admins: [switch-sign-in.md](switch-sign-in.md).

Backups and restore: [backup.md](backup.md). To remove it again completely:
[uninstall](uninstall.md).
Something does not work, or you need help: [troubleshooting.md](troubleshooting.md)
(common problems, diagnostics, a redacted log).
What xomtra does not do yet: [known limitations](../known-limitations.md). Running it
next to ha-mcp or the built-in MCP server of Home Assistant in the same AI client:
[with-ha-mcp.md](with-ha-mcp.md).

## B. Access from the internet (advanced, optional)

Only for claude.ai, Grok and other AI platforms on the web and on the phone. It replaces A on the same installation
(one access mode at a time, switched in `.env`).

1. A working installation from A (step 1).
2. [Access from the internet](claude-connector.md) – domain at Cloudflare, port forward,
   dynamic IP, the switch to `XOMTRA_PUBLIC_REACH=direct` and the connectors in claude.ai,
   grok.com and other platforms.
   Sign-in with a [Home Assistant account](ha-login.md) (default) or optionally
   [Entra ID](entra-app-registration.md).
3. Optional: a [hardened host VM](homelab-vm.md) in a DMZ (Proxmox, Debian 13).

## Reference

- [Data ingest](ingest.md) – live stream, Dagster jobs, backfill from the running
  Home Assistant.
- [Catalog and MCP data tools](mcp-tools.md) – catalog, tools, roles and policy, SQL
  limits, audit.
- [Admin GUI and Dagster UI](admin-gui.md).
- [News from xomtra](news.md) – what the card News shows, what is sent once a day, the
  anonymous count and how to turn either off.

Placeholders used in all guides: `<public-host>` (public DNS name of the MCP server),
`<local-host>` (name or IP of the server in the LAN),
`<public-ip>`, `<dmz-cidr>`, `<tenant-id>`, `<client-id>`. Keep real values in `.env` only, never in the repository.
