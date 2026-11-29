# Changelog

## 0.12.0 - 2026-11-29

### Upgrade notes

- Upgrade note: this release versions the database schema (ADR 101). The first start runs the new init service `migrate` (in the add-on its `init-databases` step), which records the schema in the table `xomtra_schema`; the lake gets `meta.xomtra_schema`. Back up before the upgrade ([backup.md](docs/setup/backup.md), in the add-on a backup of Home Assistant): once migrated, an older version refuses the database, and going back means restoring that backup. `docker compose run --rm migrate status` shows the versions afterwards. (#124)
- Upgrade note (Docker): an `.env` copied from an `.env.example` of an earlier version has the lines `XOMTRA_MCP_IMAGE`, `XOMTRA_INGEST_IMAGE` and `XOMTRA_CADDY_IMAGE`, which keep the old images after the upgrade, so the new service `migrate` fails. Check with `grep -n '_IMAGE=' .env` and remove or comment them out before `docker compose up -d` (docs/setup/docker.md, Upgrade); `.env.example` no longer sets them. (#126)
- Upgrade note: The audit database gets a column and a table for the time zone (ADR 108). The migration runs by itself at the start; back up first as for every schema change of 0.12. (#129)
- Upgrade note: on a host with many entities the long correlation window may become shorter than 365 days after the upgrade (with 1 GiB, e.g. 500 series: 270 days, 1000 series: 60 days); findings of the window no longer computed are removed after the first nightly run. To keep 365 days, set *Analysis window* to 365 in the admin GUI; the run then warns when it may use more memory than the host safely allows. (#133)
- Upgrade note: Time zone (ADR 108): a Docker installation that was already connected to Home Assistant and is upgraded without `XOMTRA_TIMEZONE` keeps UTC, as before. Set `XOMTRA_TIMEZONE`, which always wins, to use another time zone; removing the pin to follow Home Assistant comes with the time zone field of the admin GUI. An installation with `XOMTRA_TIMEZONE` keeps it; delete the line from `.env` to use Home Assistant's. An installation not connected yet, and the add-on, use Home Assistant's time zone. (#134)
- Upgrade note (hot backups): the lake maintenance now deletes files that only an expired snapshot used 12 to 24 hours after the expiry, and the first night after the upgrade deletes the backlog. A hot backup that dumps the catalog first and copies the files afterwards should finish within about 12 hours; take one before the upgrade if you keep long-running backups (docs/setup/backup.md). (#137)
- Upgrade note: `XOMTRA_ANALYSIS_MEMORY_BUDGET` (new in this release) needs a unit: `1536MiB` or `3GiB`, not a bare number. A bare number stops the ingest at start with a validation error of `analysis_memory_budget` ("not a memory size: '2048'"); `auto` (the default) is not affected. (#140)
- Upgrade note: the audit database gets an empty schema `news` (migration 0004, ADR 075), used later by the news channel of the admin GUI. Nothing to do; the channel itself is not active yet. The migration runs by itself at the start; back up first as for every schema change of 0.12. (#135)

### Added

- Usefulness evaluation (preregistration v2): `python -m hacore.public.usefulness_gate`
  computes the gate for using AI ratings (section 4) from the panel's forms, the
  adjudication with revotes and the AI ratings, with household cluster-bootstrap
  intervals, and reports `pass`, `fail` or `incomplete`. `rating_kit forms --html` writes
  an offline HTML form per rater (one finding per screen, answers kept in the browser,
  exported as the CSV form). The job `usefulness-sample` writes the HTML forms and the
  list of drawn ids to commit before rating. CSV forms saved back by a spreadsheet
  (byte order mark, semicolons) are read.

### Changed

- **Versioned database schema** (ADR 101): the tables, functions and grants of the
  database `audit` are numbered migrations (`hacore.migrations`, command
  `xomtra-migrate`), recorded in the new table `xomtra_schema`. Compose runs them in the
  new init service `migrate` (after `postgres-init`, before `ducklake-init`), the add-on
  in its `init-databases` step. `ensure-databases.sh` now creates only roles and
  databases. The first migration is the schema of 0.11.0, so existing installations pass
  it without a change. A database migrated by a newer version is refused with a clear
  message; going back means restoring a backup.
  `docker compose run --rm migrate status` shows the versions.
- **Versioned schema of the database `ops` and of the lake** (ADR 101): the tables of the
  built-in worker are migrations of the component `ops` (the worker no longer creates
  them), the tables xomtra writes to the lake (bronze, catalog, findings, weather) have
  migrations of the component `lake`, recorded in `meta.xomtra_schema` of the lake. The
  compose service `ducklake-init` and the add-on now run `python -m hacore.migrations.lake`
  (catalog, lake migrations, check); a reset of the data (ADR 096) migrates the new lake
  again. Existing lakes pass the first migration without a change.
- **Upgrade test in CI** (ADR 101): the jobs `upgrade (compose)` and
  `upgrade (add-on)` start the previous release with data and upgrade it to the commit;
  `scripts/release.py prepare` requires an upgrade note recommending a backup when the
  schema changed. Plan for a major upgrade of Postgres in docs/setup/backup.md. The
  compose job writes a sentinel finding and a dismissal before the upgrade and checks
  that both are kept.
- Contributors add a fragment `changelog.d/<PR>.<kind>.md` instead of editing CHANGELOG.md; `scripts/release.py prepare` merges the fragments into the release, and the check `pr-rules` refuses edits of CHANGELOG.md outside the release pull request. (#122)
- The worker of the Home Assistant add-on runs the nightly analyses (job `catalog_daily`: profile, correlations, anomalies) in a child process: running out of memory fails only that run, and the live stream keeps running. Each run of `catalog_daily` records its peak memory (`peak_rss_mib` in `worker.job_run`). (#125)
- The nightly correlations pick their long window from a memory budget (ADR 078): `auto` (the default) takes the longest of 30–365 days whose measured peak fits into 90 % of the budget (1 GiB in the add-on, 2 GiB in compose, at most 25 % of the RAM), and with too many series for even 30 days only the longest series are analysed. The window can be fixed on the admin page of the analysis parameters (*Analysis window*). The choice is logged and stored with the result of each run. (#133)
- The time zone no longer needs `XOMTRA_TIMEZONE` (ADR 108): xomtra takes the time zone of the connected Home Assistant, else the container's `TZ`, else UTC with a warning. `XOMTRA_TIMEZONE` still overrides it. It decides the daily and weekly jobs, the days and weeks of the MCP tools and the hour of the day and day of the week in the analyses; a change takes effect within 10 minutes without a restart. The Dagster schedules tick every 15 minutes in UTC and run at the local time, also across daylight saving changes: once in a repeated hour, and right after the gap when the local time is skipped. (#134)
- In the add-on, the window of the nightly correlations now follows the real runs (ADR 078): a peak above 90 % of the memory budget shortens it by one step the next night, 7 calm nights (under 60 %) lengthen it by one step up to the table, and a run that runs out of memory is retried at once with a window one step shorter (trigger `retry-out-of-memory`); when the retry runs out of memory too, the next night starts below that retry (two steps per such night) until a run succeeds. `XOMTRA_ANALYSIS_MEMORY_BUDGET` now needs a unit (`1536MiB`, `3GiB`). (#140)

### Fixed

- The daily lake maintenance deleted replaced data files only 14 days after they stopped being used, not after the 7 days of the snapshot retention: the cleanup counted the retention a second time. Object storage could hold more than twice the size shown in the admin GUI. Files are now deleted at the run after the snapshot expiry (about 8 days after the rows were deleted or rewritten); the first night after the upgrade deletes the backlog. The overview shows the space held by old snapshots and the files awaiting deletion next to the lake size. (#137)
- Hot backups: a file that only an expired snapshot used is now deleted 12 to 24 hours after the expiry (before: 7 more days). A backup that dumps the catalog first and copies the files afterwards should finish within about 12 hours, otherwise files of its oldest snapshots may be missing; its current data stays complete (docs/setup/backup.md). (#137)

### Security

- Development (ADR 103): every pull request is checked by an authorization matrix of
  all admin routes and MCP tools against every role and missing or forged headers,
  cookies and tokens, and reviewed by an AI session of its own. The review sends the
  diff to the Anthropic API from CI; see docs/development.md and docs/security.md.
- Development (ADR 105): when the API cannot answer (spending limit, rate limit, error),
  the AI review lets an ordinary pull request pass with a warning that the maintainer
  answers with a note; pull requests labelled `security` and changes to `.github/` or
  `scripts/` (also renamed away from there) still fail, as do a missing key and an
  answer outside the schema.
- Add-on admin GUI behind Home Assistant Ingress is fail-closed: a user is xomtra.Admin
  only when Home Assistant proves them an administrator (the groups the Supervisor
  sends, or else Home Assistant's user directory). Before, a request without the
  groups header made any named HA user an Admin. Other users get the role given to
  them on the page *Access*, or are refused; users deactivated or removed in Home
  Assistant are refused. The add-on now also records Home Assistant's user directory
  every 5 minutes, so tokens follow demoted or deactivated users.
- The AI review of pull requests also fails during an outage of the API when a pull request changes the code of sign-in, sessions, roles, tokens, secrets, the SQL guard or the proxy, and it refuses an answer whose findings lack a required field. (#123)
- `main` no longer requires signed commits of pull requests (ADR 106): every commit on `main` is a squash commit that GitHub signs, and the maintainer approves every pull request as code owner, including the most recent push. (#123)
- The time zone that Home Assistant reports is stored only after it is checked as an IANA name, and the MCP server can read the stored time zone only through one read-only database function (ADR 108). (#129)
- The SQL guard of `query_sql` resolves the names of common table expressions by their scope, as DuckDB does, and refuses CTEs named like DuckDB's catalog views. Update to this release. (#131)
- The one-time decision that keeps an upgraded Docker installation on UTC can only be made by the ingest's database role, once, and only to pin UTC; every service still reads the time zone through one read-only function (ADR 108). (#134)

## 0.11.0 - 2026-11-28

**Upgrade: read this first.** This release changes how sign-in, roles and tokens work
(ADR 096–098). After the upgrade:

- **Everyone is signed out of the admin GUI once**: sessions now live in the database.
- **Roles are xomtra's own**, given on the page *Access*. With Entra ID, a user's app
  role is taken over **once**, at their first sign-in after the upgrade; later changes
  of app roles in Entra have no effect.
- **MCP tokens issued before keep their fixed role** until you revoke them; new tokens
  follow the role of the user who issued them. `XOMTRA_HA_ALLOWED_USERS` matches HA
  user **ids only**, no names.
- **The MCP server no longer has the Home Assistant token**. Nothing to do: the admin
  GUI and the ingest keep theirs. Connector access tokens now live 60 minutes; Claude
  renews them on its own.
- **Setup codes work once** (and for 24 hours); `xomtra-admin setup-link` prints a new
  one each time. The first Entra admin signs in through that link.
- **The data are bound to one Home Assistant instance**: the first connection after the
  upgrade binds the existing data; a different instance is refused until an admin
  decides on the page *HA instance*.

### Security

- The MCP server holds no Home Assistant token any more (ADR 098). It is the service
  facing the AI clients (and the internet in the public mode), so a compromise of it
  must not give a token that can control the house. It no longer gets
  `XOMTRA_HA_TOKEN` or `XOMTRA_SETTINGS_KEY`, and its database role can no longer read
  the stored (encrypted) token, only the address and version (`setup.ha_status()`).
  The admin GUI now reads Home Assistant's user list every 5 minutes for the Claude
  connector (`access.ha_user.is_active`); before, the MCP server did.
- Claude connector with the Home Assistant sign-in: access tokens live 60 minutes
  (`XOMTRA_ACCESS_TOKEN_MINUTES`, 15–60) instead of the whole session. Claude renews
  them with its refresh token; the renewal is checked against the session and the
  user's state and never goes to Home Assistant. The sign-in still lasts
  `XOMTRA_SESSION_DAYS`. Upgrade note: access tokens issued before keep their lifetime;
  *Disconnect* on the page *Access* ends such a sign-in at once, as before.
- The OAuth consent screen is set on explicitly for both sign-ins, so a change of the
  library default cannot turn it off.
- Users and roles are xomtra's own (ADR 097 B). Home Assistant and Entra ID only say who
  someone is (`ha:<user id>`, `entra:<tenant>:<object id>`); the role is given on the
  admin page *Access*, in the add-on and the Docker edition alike. The admin GUI checks
  the roles of every page and action on the server and refuses everything else (403,
  written to the audit log). A user with `xomtra.Reader` signs in only for their own
  MCP tokens: no settings, audit log, catalog, findings or entity changes.
- MCP tokens have the role of the user who issued them, like long-lived tokens in Home
  Assistant: when the user's role changes or they lose access, their tokens follow
  within 30 seconds. An admin may limit a token to `xomtra.Reader`. Admins see and
  revoke every token, everyone else only their own.
- Admin GUI sessions live in the database (ADR 098): sign-out ends the session, every
  request reads the current role, and *Disconnect everywhere* on the page *Access* ends
  all sessions of a user.
- One-time codes (ADR 098 N4): the setup link and the first Entra admin come from
  `xomtra-admin setup-link`; a code has 160 bits, is stored only as a hash, works once
  and for 24 hours.
- Access lists match Home Assistant users by id only (ADR 098 N7); names are not
  unique.
- The page *Access* says when xomtra cannot see users removed or deactivated in Home
  Assistant (its own HA token has no admin rights), and to disconnect them by hand
  (ADR 098 N1.1).

### Added

- The data are bound to one Home Assistant instance (ADR 096). xomtra recognises the
  instance by a fingerprint of the random ids of its devices and entities (Home
  Assistant gives API clients no instance id) and checks it on every new connection: a
  new URL or token in the admin GUI, and every connect of the ingest. When another
  instance answers, nothing of it is written; the admin GUI asks whether to keep the
  data (nothing changes) or to drop them and start over with the new instance, after a
  backup step and a typed confirmation word. New admin page *HA instance* with the
  instance, conflicts and the history of resets. An existing installation binds its
  data on the first connection after the upgrade, checked against the registries in
  its lake. See [Admin GUI](docs/setup/admin-gui.md#home-assistant-instance-of-the-data-adr-096).
- The live stream reads the Home Assistant connection again before every reconnect: a
  new token entered in the admin GUI no longer needs a restart of the ingest.
- Admin: a new page *Hidden from Reader* (`/admin/reader`, cs *Co Reader nevidí*, ADR 097)
  sets what the role `xomtra.Reader` does not see: whole domains with their numbers of
  entities, the location patterns, exceptions for single entities (show one
  `device_tracker`, hide one sensor), the state attributes, the views it may read and its
  rows per call. The defaults are those of the policy file, so nothing changes until an
  admin saves. Every change is kept in the audit database with who, when and why and is
  written to the audit log; the MCP server applies it within 30 seconds in every tool,
  `query_sql` included. Tools stay as in the policy file; `xomtra.Admin` is unchanged.
  Domains added in Home Assistant since the last change are marked *new*.
- Admin: a new token chooses its role on two cards: `xomtra.Reader` (recommended, the
  default) lists what is hidden from it with the numbers of entities and links to the new
  page; `xomtra.Admin` warns that a leaked Admin token reveals more.

### Changed

- Entra ID: app roles are no longer needed. The first admin signs in through the
  one-time link of `xomtra-admin setup-link`, and gives everyone else their role on the
  page *Access*. Upgrade note: a user's app role becomes their role in xomtra once, at
  their first sign-in after the upgrade; later changes of app roles in Entra have no
  effect.
- Upgrade notes for ADR 097 B: MCP tokens issued before keep their fixed role until
  revoked. `XOMTRA_HA_ALLOWED_USERS` takes HA user ids only; names no longer match.
  Setup codes are longer (eight groups of four); `xomtra-admin setup-link` prints a new
  one each time, and a used one does not work again. The token form has no field
  *for whom* any more: the token is the issuer's.
- Live stream: commits to the lake every 5 minutes instead of every 30 s (buffer up to
  20,000 rows), about 90 % fewer DuckLake snapshots from the stream (issue #101).
  Answers and analyses are unchanged: they read silver, rebuilt hourly. The admin card
  *Last data state change* may now be up to 5 minutes behind. Docker: set
  `XOMTRA_STREAM_FLUSH_SECONDS` / `XOMTRA_STREAM_MAX_BUFFER` in `.env`; the health check
  of `ingest-stream` follows the interval (unhealthy after three missed commits).
- `ha_overview` (Admin) counts floors, areas and devices with entities and the
  entities per domain from the registries in the Data Lake instead of asking Home
  Assistant live; its `home_assistant_version` is the one recorded when the connection
  was set up (empty when it is set in `.env`).
- Admin: the page *Retention* says at the top that its periods are those of the xomtra
  Data Lake, not of Home Assistant (whose recorder has its own retention).
- Admin: the page *Retention* has a new section *Data Lake* above the lake's tables,
  opening with a highlighted panel on backups. In the add-on it is the note that Home
  Assistant backups do not include the lake (moved from *Overview*); in the Docker
  edition it says to back up the Data Lake and the other volumes and links the
  [backup guide](docs/setup/backup.md).
- Admin: the pages *Answers* and *Tokens* are called *MCP setup* and *MCP tokens*
  (cs *MCP Setup*, *MCP Tokeny*), so it is clear they set up the MCP connection of the
  AI assistants; their addresses `/admin/answers` and `/admin/tokens` stay.
- Admin: the page *Analysis settings* is called *Analysis parameters* (cs *Parametry
  Analýz*); its address `/admin/analysis` stays.
- Admin: the page *Audit* is called *Audit log* (cs *Audit Log*); its address
  `/admin/audit` stays.

### Fixed

- Local access: `https://<address>/` redirects to the admin GUI (`/admin/`) instead of
  answering "Not found".
- Docs: [Docker Compose](docs/setup/docker.md) names the admin GUI address
  `https://<address>/admin/` and that `docker compose up -d` alone does not print the
  setup link.
- A new installation before its first catalog run: `search_catalog` and `get_findings`
  return an empty result with a note that the catalog is not built yet, and
  `describe_entity` says so, instead of the DuckDB error *Table with name
  catalog_entity does not exist*.
- `xomtra-ingest catalog` on a new installation before the first hourly ingest runs the
  ingest sync first (registries, statistics, SQLMesh) instead of failing with *Table
  silver.entities does not exist*.

## 0.10.0 - 2026-11-28

### Added

- Admin: *Overview* shows the size of the data lake (its data files according to the
  DuckLake catalog).
- Admin: *Overview* shows the free space on the disk also in the Docker edition (the
  `admin` container mounts the SeaweedFS volume read-only at `/disk`,
  `XOMTRA_DISK_PATH`), with a warning below 10 %.
- Docs: [backup and restore](docs/setup/backup.md) of the Docker Compose installation,
  cold (volumes with the stack stopped) and hot (Postgres dump first, then the lake
  files through S3 with rclone), with the reason for the order and what to restore.

- Retention set in the admin GUI: the page Retention has a form for each of the three
  periods (states, 5-minute statistics, hourly statistics; 1 to 3650 days), with a
  reason, the history of changes and *Reset*. A saved period wins over the
  installation's configuration and applies from the next retention run, without a
  restart; a shorter period asks for a confirmation, because the next run deletes the
  older data. Every change is in the audit (ADR 094). The page no longer tells you to
  edit `.env` or restart containers.

  Upgrade note: nothing to do. `XOMTRA_*_RETENTION_DAYS` in `.env` and the add-on's
  options `*_retention_days` keep working and are now the default that a value saved in
  the admin GUI overrides.
- Docs: complete uninstall of the Docker Compose installation
  ([docs/setup/uninstall.md](docs/setup/uninstall.md)): optional backup of the volumes,
  `docker compose down -v --rmi all`, the Claude clients and the CA certificate, the
  token and user in Home Assistant, and the public setup.
- Release asset `xomtra-<version>-compose.tar.gz` with `xomtra/deploy/compose` of the
  tag, covered by `SHA256SUMS`: Docker Compose installs and upgrades without git.
- Docs: cosign runs in its official container pinned by digest, no installation needed.

### Changed

- Docs: the installation is split into two separate paths. **Local access** (LAN or
  VPN, personal tokens) is the default and the first one in
  [docker.md](docs/setup/docker.md) and [the setup overview](docs/setup/README.md);
  **access from the internet** for claude.ai ([claude-connector.md](docs/setup/claude-connector.md))
  is an advanced guide on top of it: requirements, the switch in `.env` with
  `docker compose up -d --force-recreate`, what stops working (personal tokens) and the
  way back. It states that an installation runs one access mode at a time and that the
  admin GUI cannot switch it, and that the Home Assistant sign-in of the connector needs
  `XOMTRA_HA_URL` in `.env`.

- Docs: Docker Compose installs and upgrades from the release archive
  `xomtra-<version>-compose.tar.gz` checked with `SHA256SUMS` (`curl` and `tar`, no
  git); [docs/setup/docker.md](docs/setup/docker.md) has a new section *Upgrade*.
- Admin: the Home Assistant card on *Overview* and after the setup shows the address
  (FQDN or IP) of the connected Home Assistant instead of its version and response time;
  in the add-on it says *this Home Assistant*.
- Admin: the *Overview* card *Last state in lake* is now *Last data state change*; it is
  the time of the newest state change stored in the lake, not of a page refresh.
- Admin: *Last statistic* on *Overview* is now *Last hourly statistic* and shows the
  newest hourly statistic only (before, a 5-minute one could be newer).

### Removed

- Docker compose: the lite override `deploy/compose/compose.lite.yaml` (ADR 095). The
  Docker compose installation is the full edition only (SeaweedFS, Dagster); it is
  meant for a machine with enough memory, not for a small server. The lite edition
  (worker, lake on the local disk) stays in the Home Assistant add-on. Upgrade note:
  installations started with `compose.lite.yaml` (or `COMPOSE_FILE=...:compose.lite.yaml`
  in `.env`) keep the file from their current version; their lake is in the volume
  `lake-data` and does not move to SeaweedFS. To move to the full edition, install it
  anew (new volumes); it loads the history again from what Home Assistant still holds.

### Fixed

- Admin GUI: dates are written as the language of the admin writes them (for example
  27. 11. 2025 in Czech, 27.11.2025 in German) already on the server, and the cut-off
  date on Retention is formatted like every other date (it was ISO).
- Admin GUI: the page Catalog of a new installation explains that the catalog is
  profiled once a day at 04:15 (in `XOMTRA_TIMEZONE`) and shows its entities after the
  first night, instead of an empty table; the empty choice of the kind filter reads
  "all kinds". To profile right away: `docker compose exec dagster-daemon xomtra-ingest
  catalog`.

## 0.9.2 - 2026-11-27

### Added

- Claude Desktop without trusting a certificate: in the local access mode the extension
  downloaded from the admin GUI (**Download for Claude Desktop** after issuing a token,
  also on Connect clients) carries the root certificate of the server's own CA and
  trusts only it (pinned), so nothing has to be imported into the computer. The admin
  GUI reads the certificate from Caddy inside the compose network
  (`XOMTRA_LOCAL_CA_URL`, an internal listener on port 8081 that is not published). The
  token is still entered at install and never part of the file. An extension from
  before a new installation of the server says to download it again. Claude Code and
  other clients still need the CA trusted as described in docs/setup/local-access.md.

  Upgrade note (Docker compose): take the new `deploy/compose/compose.yaml` together
  with the new images (it sets `XOMTRA_LOCAL_CA_URL`), then `docker compose up -d`.
  With an older compose file the download keeps working, only without the certificate.

### Changed

- Admin GUI, clearer structure and texts: the menu starts with Findings, Answers and
  Tokens; Drift is called Entity changes; the page Answers has one introduction and folds
  the text of a factory set; Tokens says in one line which assistants can connect (the
  details stay on Connect clients); Analysis settings opens with the advice to leave
  working settings alone and no longer cites ADR numbers; Retention in the add-on names
  the add-on's options instead of Dagster and `.env`; Findings explains a dismissal
  without internal names and translates its columns and types. Czech and German texts
  reviewed (German now uses "du", as Home Assistant does).
- Admin GUI, Tokens: the picture of the flow no longer has the Claude Desktop button
  (the page of a new token has the download), and the arrow labels sit above and below
  the boxes, so that longer translations no longer run into them. The note on the style
  of the answers moved from Tokens and Connect clients to the page Answers.
- Admin GUI (Docker compose): the menu no longer links to the Dagster UI; it stays
  reachable for administrators at `/admin/dagster/`.
- Admin GUI: the page Access is in the menu only where it has something to manage (the
  Claude connector with Home Assistant sign-in, public mode). With personal tokens, the
  add-on or Entra ID it had only a sentence; `/admin/access` leads to Tokens, which
  carries the Entra note.
- Admin GUI: when Home Assistant cannot be reached (setup page and Overview), a sentence
  says why and what to try, in every language of the admin GUI: `https://` on a plain
  HTTP port ("try http://"), an untrusted certificate, a name this server cannot
  resolve, nothing listening on the port, another server or a proxy without WebSockets
  answering, a timeout, or a rejected token. The technical message follows as a detail.

### Fixed

- An address that answers HTTP but not with a WebSocket upgrade no longer ends in an
  internal error on the setup page; it is reported like any other connection error.
- Setup page: whitespace copied with the access token (a line break from a wrapped
  terminal line, a trailing newline) is dropped instead of making Home Assistant reject
  the token, and the token field asks password managers not to fill in a saved password
  (`autocomplete=new-password`).
- Setup page: an address without a port (`http://192.168.1.10`) means port 80 or 443,
  where often another server answers. The setup now tries Home Assistant's port 8123 as
  well and stores that address if it works; otherwise the error says that the port is
  missing. The example in the URL field shows the port.
- Claude Desktop extension: a certificate the computer does not trust
  (`unable to get local issuer certificate`) is no longer reported with the network
  hint (Local Network permission). The message says to choose `xomtra-ca.crt` as
  *Certificate of the server*, that a chosen file is not the CA of this server, or that
  the certificate is for another name.
- Docs (local access) and the Connect page: trusting xomtra's CA is required for Claude
  Desktop and Claude Code, with the commands for macOS, Windows and Linux and how to
  compare the fingerprint on both sides.

## 0.9.1 - 2026-11-27

### Added

- Findings record their provenance in `catalog.finding` and the weekly snapshots:
  `analyzer` (`correlations` or `anomalies`), `pack` and `pack_version` (the parameter
  pack, `home`) and `source_instance` (`ha`). The columns are added to existing lakes on
  the next analysis run; older rows stay empty (ADR 089, preparation for data plugins).
- Development: `uv run lint-imports` checks the boundaries between the domain-neutral
  modules and the Home Assistant modules (import-linter contracts, also in CI).

### Changed

- Docker compose: the installation ends with the one-time setup link on the terminal,
  `docker compose up -d && docker compose exec admin xomtra-admin setup-link`, instead of
  searching for it in `docker compose logs admin` (where it stays as well). The new
  command `xomtra-admin setup-link` prints the link while Home Assistant is not
  connected, and where to sign in once it is.
- Docs (Docker compose): new step "0. Address" (the LAN address works without settings;
  a name goes into `.env` before the first start and only has to resolve on the
  clients). Changing the address later needs `docker compose up -d --force-recreate`,
  not just `up -d`, so that every service takes the new address.

### Fixed

- Docker compose: the first `docker compose up -d` of a new installation could stop with
  "dependency failed to start: container xomtra-seaweedfs-1 is unhealthy". SeaweedFS
  started alongside `secrets-init`, exited before its S3 keys were written, and compose
  gave up although the container came up healthy a few seconds later. SeaweedFS now
  waits for `secrets-init`; a test checks that every service reading the secrets volume
  does (full and lite edition).

Older versions: https://github.com/xomtra/xomtra/blob/main/CHANGELOG.md
