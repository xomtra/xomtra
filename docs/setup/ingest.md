# Data ingest (phase 1a.2)

The ingest copies the history of Home Assistant into the lake and keeps it current:

| Part | What it does | Runs as |
| --- | --- | --- |
| Live stream | every `state_changed` event into `bronze.ha_states`, committed every 5 minutes (`XOMTRA_STREAM_FLUSH_SECONDS`, or after `XOMTRA_STREAM_MAX_BUFFER` rows); after a reconnect it fills the gap from the HA history API (catch-up) | service `ingest-stream` |
| Hourly ingest | registries and statistics metadata (change log), 5-minute and hourly statistics, then SQLMesh `bronze → silver` | Dagster job `ingest_hourly`, every hour at :07 |
| Retention | deletes old rows (states 365 days, 5-minute statistics 365 days, hourly statistics 5 years by default), compacts files, expires snapshots | Dagster job `retention_daily`, 03:30 |
| Catalog | profile of every entity over 30 days and drift against the previous day into `catalog.entity` / `catalog.drift` (see [mcp-tools.md](mcp-tools.md)) | Dagster job `catalog_daily`, 04:15 |
| Restate after outage | recomputes silver for a range of states or statistics that arrived late, after a longer outage | Dagster sensor `restate_after_catchup` → job `silver_restate` |
| Backfill | the state history Home Assistant still has (recorder, 10 days by default) | Dagster job `history_backfill` or CLI, once |

Everything is idempotent: rows are keyed by `(entity_id, last_updated)` for states and
`(statistic_id, period, period_start)` for statistics, so repeated runs and the
catch-up never create duplicates.

Data comes only from the running Home Assistant instance. History older than what its
recorder still holds is not imported (no import from backups, ADR 033).

Layers in the lake (DuckLake, schema per layer):

* `bronze.ha_states`, `bronze.ha_statistics`, `bronze.ha_registry` – raw data with
  `source` (`ha_live`, `ha_history`, `ha_api`; `ha_catchup` for states received live
  while an unfinished catch-up broke off) and ingest time.
* `silver.states`, `silver.statistics` – deduplicated, typed (`state_value`,
  `is_missing`), incremental per hour; `silver.entities`, `silver.statistics_meta`,
  `silver.registry_current` – current catalog (device, effective area, floor, labels,
  unit, device class, state class).

## 1. Home Assistant user and network

The ingest uses the same `XOMTRA_HA_URL` / `XOMTRA_HA_TOKEN` as the MCP server: a
long-lived token of a dedicated **non-admin** user (an administrator's is refused).
xomtra only reads (registries, history, statistics) and never calls services; the
contract tests in CI verify that a non-admin user is enough on every pull request. Home Assistant has no read-only tokens,
so a non-admin user can still control devices (it only cannot administer Home
Assistant); the read-only guarantee is xomtra's code. A dedicated user lets you revoke
xomtra's access at any time without touching your own account. The VM needs TCP 8123 to Home Assistant (firewall rule from
the DMZ to the HA host only).

## 2. Configuration (`.env`)

New values compared to 1a.1 (see `.env.example`):

```bash
XOMTRA_INGEST_IMAGE=ghcr.io/xomtra/xomtra-ingest@sha256:...   # verified digest
OPS_PG_PASSWORD=<openssl rand -hex 32>   # role owning the Dagster + SQLMesh databases
XOMTRA_STATES_RETENTION_DAYS=365            # state history
XOMTRA_STATISTICS_5MIN_RETENTION_DAYS=365   # 5-minute statistics
XOMTRA_STATISTICS_HOUR_RETENTION_DAYS=1825  # hourly statistics (5 years)
# XOMTRA_TIMEZONE=Europe/Prague         # only to override Home Assistant's (ADR 108)
```

Verify the image signature like the others (README, `cosign verify`) and pin the digest.

The three retention values are the defaults: a period saved in the admin GUI on the page
Retention wins over them and applies from the next run, without a restart
([admin GUI](admin-gui.md#retention-adr-094)).

### Editions: full and lite (ADR 050)

`XOMTRA_EDITION` selects the defaults of a resource profile; every value can still be
set explicitly with its own variable.

| | `full` (Docker compose, VM) | `lite` (Home Assistant add-on only) |
|---|---|---|
| Lake data files | object storage (`XOMTRA_S3_*`) | local directory `XOMTRA_LAKE_DATA_PATH` |
| State / 5-minute / hourly retention | 365 / 365 / 1825 days | 90 / 90 / 1825 days |
| DuckDB memory per process | 2 GB | 512 MB |
| DuckDB memory in the nightly analysis | 1 GiB | 512 MB |

`XOMTRA_LAKE_DATA_PATH` (an absolute path) puts the data files on the local file
system; the `XOMTRA_S3_*` variables are then not needed and the DuckLake catalog stays
in Postgres. Keep the directory on an SSD, not on an SD card or eMMC.

**Worker of the add-on.** The Docker compose installation is always the full edition
(ADR 095): it is meant for a machine with enough memory, not for a small server. The
lite edition runs only in the [Home Assistant add-on](home-assistant-addon.md), where
one `worker` process (`xomtra-ingest worker`) runs the live stream and the scheduled
jobs with the same schedules as Dagster (hourly ingest at :07, retention 03:30,
analyses 04:15, weekly snapshot Monday 07:00, in the time zone of Home Assistant).

The worker records its runs in the Postgres database `ops` (`worker.job_run`, kept 90
days). Jobs run one at a time; a schedule missed while the worker was down runs once
after the start. The nightly analyses (job `catalog_daily`: profile, correlations,
anomalies) run in a child process of the worker, which reads its settings from the
same environment: when they run out of memory, only that run fails (with
`out_of_memory` in its result) and the stream keeps running. Each run of
`catalog_daily` records its peak memory (`peak_rss_mib` in its result). Below 10 % free
space on the lake's disk (`XOMTRA_WORKER_MIN_FREE_RATIO`) it logs a warning and runs the
retention early, at most once a day. Below 3 % (`XOMTRA_WORKER_STOP_FREE_RATIO`, `0` turns it off) the
stream and the writing jobs pause, only the retention runs; once there is space again
the stream catches up from Home Assistant's history (up to
`XOMTRA_STREAM_MAX_CATCHUP_DAYS`). The admin GUI shows the free space on the overview.

## 3. Deploy

```bash
sudo -i
cd /opt/xomtra
cp -r ~<admin>/xomtra/deploy/compose/. /opt/xomtra/   # keeps your .env
editor .env                                              # values from step 2
docker compose pull
docker compose up -d
docker compose ps        # postgres-init, migrate, ducklake-init exited (0), ingest-stream healthy
docker compose logs -f ingest-stream                     # "Authenticated to Home Assistant"
exit
```

`postgres-init` runs on every `up` and creates missing roles and databases, so an
existing 1a.1 installation gets the `dagster` and `sqlmesh` databases without touching
the DuckLake catalog. It also keeps the role passwords in sync with `.env`. Right after
it, `migrate` brings the tables of the databases to the schema of the new version
(numbered migrations, ADR 101; see [Upgrade](docker.md#upgrade)).

## 4. Dagster UI

Open `https://<public-host>/admin/dagster/` from the admin network after signing in to
the [admin GUI](admin-gui.md). The UI has no port of its own on the host (ADR 161).

When Caddy or the admin GUI does not run, use the `dagster` command on the server, in the
[stack directory](docker.md#find-the-stack-directory):

```bash
docker compose exec dagster-daemon dagster run list --limit 10
docker compose exec dagster-daemon dagster job launch \
  -w /app/dagster/workspace.yaml -j ingest_hourly
docker compose exec dagster-daemon dagster schedule list -w /app/dagster/workspace.yaml
```

With Docker Engine on Linux (not tested with Docker Desktop or rootless Docker) the UI
itself also opens over an SSH tunnel to the address of its container. This way it asks for
no sign-in, so close the tunnel afterwards. The address changes when the container is
created again:

```bash
# on the server: prints the address
docker inspect -f '{{(index .NetworkSettings.Networks "xomtra_dagster").IPAddress}}' \
  "$(docker compose ps -q dagster-webserver)"
# on your computer, then open http://127.0.0.1:3000/admin/dagster/
ssh -L 3000:<address>:3000 <admin>@<vm-ip>
```

The schedules `ingest_hourly`, `retention_daily` and `catalog_daily` are active from the
start. Jobs
run one at a time (queued run coordinator); the live stream runs next to them.

## 5. First backfill

Copy what Home Assistant still has in its recorder (default 10 days of states, 10 days
of 5-minute statistics, hourly statistics for up to 5 years):

```bash
sudo docker compose -f /opt/xomtra/compose.yaml exec dagster-daemon \
  xomtra-ingest backfill --start 10d
sudo docker compose -f /opt/xomtra/compose.yaml exec dagster-daemon xomtra-ingest sync
```

Or in the UI: *Jobs → history_backfill → Launchpad*, config `start: "10d"`. The backfill
recomputes the affected silver range at the end.

## Leaving entities out (labels in Home Assistant)

Create these labels in Home Assistant (Settings → Areas, labels & zones → Labels) and put
them on an entity or on a device (a device label also covers its future entities):

| Label | Effect |
|-------|--------|
| `xomtra_no_ingest` | Not stored at all: live stream, catch-up, history backfill, statistics. Data stored before stays. |
| `xomtra_no_analysis` | Stored and queryable, but left out of correlations, anomalies and change points. |

The label ids are settings: `XOMTRA_LABEL_NO_INGEST` and `XOMTRA_LABEL_NO_ANALYSIS`
(defaults above) take the id of any label you already use. Home Assistant derives a
label's id from its name when the label is created (lower case, spaces become `_`) and
keeps it when the label is renamed later; after changing a setting restart the
`ingest-stream` and `dagster-daemon` containers.

`xomtra_no_ingest` implies `xomtra_no_analysis`. The stream reads the labels after every
connect, stores nothing before it knows them, and re-reads them every 5 minutes, also
during a long catch-up. A manual `backfill` reads them once, at its start; the
correlations on every run (from `silver.entities`, i.e. after the next hourly ingest).
Removing `xomtra_no_ingest` later backfills only what the HA recorder still keeps (its
retention, 10 days by default). Who sees what over MCP stays with `policy.yaml`.

Whether states of a labelled entity are stored shows this query (an administrator over
MCP, `query_sql`). `label_ids` holds the labels of the entity and of its device; with
another `XOMTRA_LABEL_NO_INGEST` put that id into the query:

```sql
SELECT s.entity_id, count(*) AS states, max(s.last_updated) AS newest
FROM states s JOIN entities e USING (entity_id)
WHERE list_contains(e.label_ids, 'xomtra_no_ingest')
GROUP BY 1
```

States from before you set the label are expected. The data of a single entity cannot be
deleted; the rows leave with the retention of the states.

## 6. Operations

| Task | Command (in `dagster-daemon`) |
| --- | --- |
| Run ingest + transformations now | `xomtra-ingest sync` |
| Read statistics again and fill what is missing | `xomtra-ingest sync --start 10d` |
| Recompute silver for a range | `xomtra-ingest restate --start 2026-01-01 --end 2026-02-01` |
| Retention / maintenance now | `xomtra-ingest retention`, `xomtra-ingest maintenance` |
| Stream status | `docker compose logs ingest-stream`, health check = flush heartbeat |

Notes:

* **Gaps.** After an outage of the VM or Home Assistant the stream catches up from the HA
  history API, up to `XOMTRA_STREAM_MAX_CATCHUP_DAYS` (10, the default recorder
  retention of HA). Data of longer outages is not recovered. When a catch-up reaches
  further back than the silver lookback (2 hours), the stream records the range and the
  sensor `restate_after_catchup` starts `silver_restate` for it within 5 minutes.
  The statistics of the outage arrive with the next hourly ingest; when they are more
  than 5 hours old, it records their range the same way.
  A catch-up that breaks off (Home Assistant restarts, the container stops) goes on after
  the next connection: the gap counts as filled only when all of it was read.
* **Attributes.** Live events carry all attributes; the HA recorder drops some
  ("unrecorded" attributes such as `min`/`max` of `input_number`). Rows that came from
  the history API (backfill, catch-up) can therefore have fewer attributes than live rows.
* **Units.** Statistics are in the display unit reported in `silver.statistics_meta`.
* **Deleting data.** Retention deletes rows at once; the files disappear from object
  storage after the snapshot retention (7 days): the maintenance job expires the
  snapshots that still reference them and deletes the files at its next run, about 8
  days after the rows were deleted. The overview of the admin GUI shows the space held
  by old snapshots and the number of files awaiting deletion next to the lake size.
