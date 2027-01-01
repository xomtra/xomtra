# Known limitations

What xomtra does not do, or does only in part, in the current pre-beta. Each point links
to the place that explains it. To run xomtra next to a server that controls Home
Assistant, see [xomtra with ha-mcp](setup/with-ha-mcp.md).

## What xomtra is not

- **It only reads.** There is no tool that switches, configures or automates anything
  in Home Assistant ([security.md](security.md#1-read-only-towards-home-assistant)). For
  that use ha-mcp or the built-in MCP server of Home Assistant next to it.
- **It is not real time.** The live stream is written to the lake every 5 minutes
  (`XOMTRA_STREAM_FLUSH_SECONDS`), statistics every hour, so the newest values can be a
  few minutes old ([ingest.md](setup/ingest.md)). The analyses run once a night
  (`catalog_daily`, 04:15 local time) and the weekly summary on Monday at 07:00. For the state of
  this moment ask Home Assistant itself.
- **It does not estimate who is at home.** Occupancy is not inferred from other
  sensors. Without an entity for presence (`person.*`, `device_tracker.*`, a presence
  sensor) many correlations between rooms are caused by people being at home, and the
  analysis cannot tell them apart; such runs are marked `confidence: low`
  ([analysis-evaluation.md](analysis-evaluation.md#low-power-indicator-adr-067)).
- **No forecasts** yet (energy forecasts are planned after 1.0).

## History

- xomtra collects from the day it is installed. Older **states** come only from what
  the recorder of Home Assistant still holds (10 days by default); older **hourly
  statistics** (only entities with long-term statistics) come back up to 5 years, as
  far as Home Assistant kept them. Nothing is imported from Home Assistant backups
  ([ingest.md](setup/ingest.md)).
- The add-on keeps states and 5-minute statistics 90 days by default, and is meant for
  **at most about one year**; for longer history use Docker Compose
  ([choose-edition.md](setup/choose-edition.md)).
- Home Assistant backups of the add-on hold tokens, settings and the audit, **not the
  history**. After a restore xomtra loads again only what Home Assistant still has
  ([backup.md](setup/backup.md)).
- One installation belongs to **one Home Assistant instance** (ADR 096). A second home
  needs a second installation.

## Analyses

- **Anomalies cover the last 7 days only**, measured against the usual week of the 8
  weeks before. A series needs at least 14 days of history before it can get anomalies.
  Change points are reported when they are at most 30 days old. A series needs 42 days of
  history before it can get one, because with less history too many of them would be false.
- **Not every unusual event is reported.** On synthetic households about half of the
  short spikes and dropouts are found; a missing anomaly does not mean that nothing
  happened. The admin GUI says this under the findings.
- **More false anomalies in winter and when the heating season starts or ends.** The
  usual week of a series is not yet adjusted for the outside temperature; this comes
  with version 1.0. The measured false rates are in
  [analysis-evaluation.md](analysis-evaluation.md#gate-β-point-2-false-anomalies-on-synthetic-households).
- **Correlations are hypotheses, not causes.** Small homes (fewer than 30 analysed
  series), homes where less than 80 % of the entities have an area, and homes without
  a presence entity get `confidence: low`. Trivial relations (one device, known physics
  such as PV and the sun) are hidden by default, not removed.
- **The window depends on the memory.** The analysis may use 1 GiB in the add-on,
  2 GiB in Docker Compose, and never more than a quarter of the host's RAM by default.
  With many series the correlation window is shorter than a year, or only the longest
  series are analysed (for example 1000 series fit 60 days in 1 GiB). The admin GUI
  shows the box *Analysis limits* then, and `get_findings` tells the AI not to speak
  about "the last year" ([mcp-tools.md](setup/mcp-tools.md#window-by-the-memory-budget-adr-078)).
  The whole history stays available for questions over MCP.
- Thresholds of the analysis cannot be changed in the admin GUI (ADR 113). It sets only
  operational settings: the window, anomalies and change points on or off, the findings
  kept, the display of structural relations and the time zone; retention has its own
  page, the memory budget is an add-on option or `.env`
  ([admin-gui.md](setup/admin-gui.md#analysis-parameters-adr-060-adr-113)).

## AI assistants

- **Tested:** Claude Desktop and Claude Code on a computer in your network, and
  claude.ai and Grok when the Docker installation is reachable from the internet with the
  Home Assistant sign-in. Other MCP clients with Streamable HTTP and a token header should work but are not tested yet
  ([choose-edition.md](setup/choose-edition.md)).
- **ChatGPT and other cloud assistants are not tested yet.** With the Home Assistant
  sign-in and `XOMTRA_PUBLIC_REACH=direct`, any platform that supports remote MCP servers
  with OAuth and dynamic client registration should work; it gets data only after you
  confirm the connector with its pairing code
  ([claude-connector.md](setup/claude-connector.md#other-platforms)).
- **With Entra ID only Claude can connect from the internet:** Caddy lets `/mcp` through
  only from Claude's IP ranges (`CLAUDE_IP_RANGES`). The same holds for an older
  installation that still has `XOMTRA_ACCESS_MODE=public` in `.env`.
- **The add-on serves the local network only, over plain HTTP** (port 8000, personal
  token). claude.ai and other cloud assistants cannot reach it; away from home use a
  VPN and never forward the port. Optional TLS for the add-on is not decided yet
  (ADR 076).
- Access from the internet (Docker only) needs your own domain with its DNS at
  Cloudflare, a public IPv4 address (not CGNAT), port 443 and an assistant whose plan
  allows custom connectors ([claude-connector.md](setup/claude-connector.md)).
- The answering guidelines guide the model; they are not a security boundary
  ([security.md](security.md#11-data-and-ai-clients)). What the AI client fetches goes
  to its provider under your account.

## Installation and hardware

- **Add-on:** Home Assistant OS or Supervised, amd64 or aarch64, SSD, at least 4 GB RAM
  and 20 GB free space. Not Home Assistant Green (eMMC), not SD cards.
- **Docker Compose: amd64 only** (no Raspberry Pi or ARM NAS yet), **8 GB RAM minimum**:
  the memory limits of the services add up to more than 7 GB. On a 4 GB machine the
  nightly analysis can push the host into swap for hours, and the run gives no results.
  For 4 GB use the add-on. Proxmox and VMware images are not available.
- Pre-beta: settings and tools can change between minor versions; every release lists
  them in [CHANGELOG.md](../CHANGELOG.md) with upgrade notes.

## Data and security

- xomtra sends none of your data anywhere. Apart from the connections you set up
  yourself (Home Assistant, the sign-in provider such as Entra ID, certificates for
  access from the internet), two requests leave the installation:
  - the news request, on by default and can be turned off: once a day the admin GUI
    downloads signed news from `news.xomtra.com`, sending only its version and edition,
    no ID, and an anonymous daily count mark only when an administrator turned it on
    ([news.md](setup/news.md));
  - the Open-Meteo weather archive, optional and off by default
    (`XOMTRA_OPEN_METEO_ENABLED`): it receives the home location rounded to about 1 km
    ([mcp-tools.md](setup/mcp-tools.md#outside-temperature-history-from-open-meteo)).
- Home Assistant has no read-only tokens. The read-only guarantee is xomtra's code (an
  allowlist of commands), not a permission in Home Assistant; with Docker give xomtra
  a separate user without admin rights ([security.md](security.md#1-read-only-towards-home-assistant)).
- The MCP server holds no Home Assistant token and cannot read the other services'
  secrets. In the add-on this separation is by user and file rights inside one
  container, not by network, kernel or container; the worker and the admin GUI share
  one user ([security.md](security.md#9-containers)).
- In the Dagster UI (Docker) the button *Test* of a schedule or sensor does not work: the
  UI has no connection to Home Assistant or the lake. Schedules, the sensor and jobs
  launched by hand run as usual ([ingest.md](setup/ingest.md#4-dagster-ui)).
- Role *Reader* hides people, locations, cameras, locks and alarms only inside xomtra.
  Another MCP server in the same AI client can still show them
  ([with-ha-mcp.md](setup/with-ha-mcp.md)).
- In `query_sql` one layer, the check of the query, keeps a role to its own views, and only
  those views hide rows and columns. A role without this tool does not depend on it
  ([security.md](security.md#one-layer-between-roles-accepted-risk)).
