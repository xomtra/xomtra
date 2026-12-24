# Home Assistant add-on (lite edition)

The add-on image is built, scanned and started in CI on every pull request and
published with every release (pre-beta: settings and tools may still change between
minor versions, see the [changelog](../../CHANGELOG.md)).

The add-on needs Home Assistant OS or Supervised (installations with the Supervisor).
Home Assistant Container and Core have no add-ons; there xomtra runs next to Home
Assistant with [Docker Compose](docker.md) ([which installation to choose](choose-edition.md)).

## Installing

In the add-on store of Home Assistant, add the repository
`https://github.com/xomtra/xomtra` (three-dot menu → Repositories), then install
**xomtra**. The Supervisor pulls the signed image
`ghcr.io/xomtra/xomtra-addon-{amd64,aarch64}` of the version in `config.yaml`;
images exist for every release after 0.4.1 ([releasing](../releasing.md)).

## What runs inside

One container, supervised by [s6-overlay](https://github.com/just-containers/s6-overlay):

| Service | What it does |
| --- | --- |
| `init-xomtra` | first start: generates every internal password and key into `/data/secrets.env` (mode 600) and the Postgres cluster in `/data/postgres`; later starts only add keys introduced by newer versions |
| `postgres` | DuckLake catalog, audit, personal tokens, analysis settings (ADR 063); listens on 127.0.0.1 only |
| `init-databases` | roles and databases (the same script as compose) and the DuckLake catalog |
| `worker` | live stream from Home Assistant and the scheduled jobs (ADR 050) |
| `mcp` | MCP server for the LAN on port 8000 with personal tokens (ADR 056, 059) |
| `admin` | admin GUI in the Home Assistant sidebar (Ingress, port 8100 inside the hassio network only, ADR 070) |

Postgres runs as user `postgres`, the xomtra services as user `xomtra`; s6 itself
starts as root, as in other add-ons.

Home Assistant is reached through the Supervisor (`http://supervisor/core`) with the
add-on's own token (`homeassistant_api: true`), so no long-lived access token is needed.

Home Assistant has no read-only tokens: the add-on's token could call any service.
xomtra's code uses it only to read registries, states, history and statistics and never
calls services or changes anything. The MCP server gives the assistant read-only tools
over xomtra's own copy of the data, never direct access to Home Assistant, so the
guarantee is xomtra's open source code, not a Home Assistant permission.

## Admin GUI (Ingress)

The admin GUI opens as **xomtra** in the Home Assistant sidebar, for Home Assistant
administrators only (`panel_admin`). There is no separate sign-in: Home Assistant signs
the user in and its Ingress proxy (the Supervisor, `172.30.32.2`) passes the user in the
`X-Remote-User-*` headers. The GUI therefore accepts connections only from that address
(`XOMTRA_AUTH_MODE=ingress`) and refuses everything else. The sidebar entry only hides
the panel from other users; the GUI itself checks that the user is a Home Assistant
administrator (the groups the Supervisor sends, or else Home Assistant's user list) and
refuses every other user for whom xomtra's database holds no role. The add-on has no
page *Users* to set one, so normally only Home Assistant administrators get in. If Home Assistant's user list cannot be read, nobody is an admin of
xomtra until it can. Every page view is in the
audit with the Home Assistant user. Port 8100 is not published outside the add-on.

Menu: Overview (with the findings), Home Assistant, MCP roles, AI assistants (with connecting
clients and the Claude Desktop extension), MCP Guardrails, Data (catalog, entity changes,
retention, analysis parameters) and Audit log; the page Users exists only in the Docker
edition. The Dagster UI of the full edition does not exist here. Without the `mcp_url`
option, the connect page assumes `http://<the host you opened Home Assistant on>:8000/mcp`.

## Data

| Path | Content | In Home Assistant backups |
| --- | --- | --- |
| `/data/postgres` | catalog, audit, tokens, settings | yes (cold backup: the add-on stops while it is copied) |
| `/data/lake` | Parquet files of the lake (tens of GB in large installations) | no |
| `/data/secrets.env` | generated internal secrets | yes |

A restore without the lake (another machine, a new disk) is detected on start: the
catalog names Parquet files, but `/data/lake` is empty. The add-on then drops the
databases derived from the lake (`ducklake`, `sqlmesh`, `ops`), starts a new lake and
loads the history again from what Home Assistant still holds (states for the recorder's
`purge_keep_days`, long-term statistics in full). Tokens, audit and analysis settings
(database `audit`) stay.

### Back up and restore

1. Back up: in Home Assistant open **Settings › System › Backups** and create a backup
   that includes the add-on xomtra (or let the automatic backups include it). The add-on
   stops while it is copied and starts again by itself.
2. Restore: choose the backup there and restore the add-on xomtra. It comes back in the
   version of the backup; update it afterwards.
3. Check: the clients still connect with their tokens, and **Overview** in the admin GUI
   shows Home Assistant connected and the ingest running. The history fills up again from
   Home Assistant; what Home Assistant no longer keeps is lost.
4. Tokens you revoked and roles you lowered after the backup are valid again as they were:
   revoke them again in the admin GUI.

To keep the whole history in a backup, use the [Docker edition](backup.md).

Requirements: SSD, at least 4 GB RAM and 20 GB of free space. Home Assistant Green
(32 GB eMMC) and SD cards are not supported; for state retention over one year run
xomtra on its own machine with [Docker Compose](docker.md).

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `log_level` | `info` | log level of the xomtra services |
| `states_retention_days` | 90 | days of state history kept in the lake |
| `statistics_5min_retention_days` | 90 | days of 5-minute statistics |
| `statistics_hour_retention_days` | 1825 | days of hourly statistics |
| `mcp_url` | empty | MCP endpoint as clients in the LAN reach it, e.g. `http://homeassistant.local:8000/mcp`; shown with new tokens |
| `analysis_memory_budget` | empty | memory the nightly analysis may use, e.g. `2GiB` (at least `128MiB`); empty: the smaller of 1 GiB and a quarter of the RAM |

The time zone is Home Assistant's (`TZ` from the Supervisor).

## Building and testing locally

```bash
docker build -f addon/xomtra/Dockerfile -t xomtra-addon:dev .
addon/xomtra/smoke-test.sh xomtra-addon:dev
```

The smoke test starts the image like the Supervisor (a `/data` directory with
`options.json`, `SUPERVISOR_TOKEN`, a network like hassio), waits for the MCP server and
the admin GUI, checks that only the Ingress proxy's address may open the admin GUI, that
the secrets and the Postgres cluster are in `/data` and that a restart keeps them.
At the end it reports the memory of the idle add-on per process and fails above 2 GiB
(with an empty lake this is the floor; a real installation adds the lake's caches).
