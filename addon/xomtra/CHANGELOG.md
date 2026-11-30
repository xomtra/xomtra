# Changelog

## 0.13.0 - 2026-11-30

**Security fix for the Docker edition, upgrade recommended:** in every earlier release of the Docker (compose) edition SeaweedFS's master, volume server and filer listened without authentication on the stack's internal network, so any container there could write or delete lake files. 0.13.0 closes this (#175); the Home Assistant add-on was not affected. The release also brings the new admin menu, the time zone chosen in the admin GUI and read only enforced by permissions (ADR 107).

### Upgrade notes

- Upgrade note: Migration `audit/0005` adds the function for the time zone chosen in the admin GUI and stops accepting names such as `localtime` or `posix/…` as a time zone; nothing changes for an installation until an admin chooses a time zone. (#141)
- Upgrade note: The lake table `catalog.analysis_run` gets the columns `window_mode`, `window_reason` and `series_dropped` at the first nightly analysis after the upgrade; nothing to do. Until that night `get_findings` returns the windows without mode and reason. (#153)
- Upgrade note: Docker compose: the services `mcp` and `admin` run as their own users (uid 10003 and 10004) instead of 10001, so the MCP server can no longer read the secret files of the admin GUI and the ingest (ADR 107). Nothing to do: on the first start of this version `secrets-init` gives every secret file to the user of its service and the volume `mcp-data` to uid 10003 (`docker compose logs secrets-init` shows how many paths it changed). If you start the services with your own `user:` override, remove it for `mcp` and `admin`; files you bind-mount into them (for example `XOMTRA_POLICY_FILE`) must be readable by uid 10003 (mcp) and 10004 (admin). (#159)
- Upgrade note: Rollback to the previous version: the secret files are rewritten by its `secrets-init` on start, but the volume `mcp-data` keeps uid 10003, which the previous MCP server cannot write. Before the first start of the previous version (otherwise its MCP server does not start) run `docker run --rm -v xomtra_mcp-data:/data busybox chown -R 10001:10001 /data` (the volume holds only temporary query files and the MCP client registrations). (#159)
- Upgrade note: Home Assistant add-on: nothing to do. On the first start of this version the add-on moves the MCP server's OAuth state from `/data/home/fastmcp` to `/data/mcp/fastmcp`, gives `/data/mcp` to the MCP server's new user and makes the lake readable for it (read only; the worker and the admin GUI still write it). (#171)
- Upgrade note: Rollback to the previous version: install it as usual (restore the backup taken before the update, or reinstall the previous version). It runs every service as `xomtra` again and reads the secrets from `/data/secrets.env`, which this version keeps unchanged. MCP clients that signed in with Home Assistant (OAuth) may have to connect again, because the previous version does not find its state in `/data/mcp`; personal tokens keep working. (#171)
- Upgrade note: Docker (compose): run `docker compose up -d` as for every update; it must recreate the `seaweedfs` container (it does, the service's configuration changed). Home Assistant add-on: nothing to do. On the first start of this version `secrets-init` (compose) or the add-on generates the password of the new Postgres role `ducklake_reader` (and, in compose, a read-only key pair of the object storage), creates the role with `SELECT` on the DuckLake catalog and gives it to the MCP server. Stored secrets stay as they were; only new lines are added. In compose `docker compose up -d` recreates the `seaweedfs` container, which then listens for S3 only outside its own loopback (security fix for all previous versions of the Docker edition). (#175)
- Upgrade note: Rollback to the previous version: install it as usual. Note that in compose the previous version's SeaweedFS listens on the stack's internal network again without authentication (the security fix above is undone), so roll back only if you must. It gives the MCP server the catalog owner's credentials again and ignores the new role and keys, which stay unused and do no harm. To remove the role, in the database `ducklake`: `DROP OWNED BY ducklake_reader;` and then `DROP ROLE ducklake_reader;`. (#175)

### Added

- The admin GUI shows the time zone in use and where it comes from (*Analysis parameters*, section *Time zone*), and an admin can choose one of the IANA zones there; it then wins over `XOMTRA_TIMEZONE` and Home Assistant (ADR 108). *Follow Home Assistant* removes the choice, and also the UTC that an upgraded Docker installation kept. The services use a change within 10 minutes, without a restart. (#141)
- `get_findings` returns `windows`: for every correlation window how it was chosen (`auto` or fixed, the reason, series left out by the memory budget), with a note for the assistant when the longest window is shorter than a year (ADR 078 point 8). The run record `catalog.analysis_run` keeps the new columns `window_mode`, `window_reason` and `series_dropped`; they stay empty for runs before the upgrade. (#153)
- Documentation of what to do when the nightly analysis keeps running out of memory. (#153)
- Add-on option **Memory for the analysis** (`analysis_memory_budget`) for the memory budget of the nightly analysis (ADR 078); empty means `auto`, a size below 128 MiB falls back to `auto` with a line in the log. (#160)
- The compose file passes `XOMTRA_ANALYSIS_MEMORY_BUDGET` and `XOMTRA_ANALYSIS_WINDOW` from `.env` (default `auto`). (#160)
- Nightly memory check of the correlation run against the table of the analysis window (`python -m hacore.synthetic.memory --check`, ADR 078 point 10): fails on amd64 when a peak is more than 10 % above the table, reported on arm64. (#169)

### Changed

- Admin GUI: a new menu of eight items in the order of setting xomtra up (Overview, Home Assistant, Users, MCP roles, MCP tokens, MCP Guardrails, Data, Audit log); pages of one item are tabs under its heading. The page MCP setup is now MCP Guardrails. Addresses of the pages are unchanged. (#152)
- Admin GUI: the current findings are on the Overview (filter, dismissal, dismissed findings folded); the old address of the page Findings leads there. The entity kinds are now on Data › Catalog and the entity changes of the last 7 days on Data › Entity changes. (#155)
- Admin GUI: the item Home Assistant has the tabs Connection (state, address, entities and where the connection is set) and Instance. The Overview no longer shows the entity count and the link to change the Home Assistant URL or token; they are on Home Assistant › Connection. (#158)
- Admin GUI: the page Access is now Users (users and their roles); its old address leads there. The signed-in Claude connectors are on MCP tokens, and the role of a new token is a short choice with a link to what the Reader sees. (#165)
- Admin: every other role than Admin sees one menu item, My token, with a short page: the form and their own tokens. (#167)
- The memory table of the analysis window (ADR 078) was measured again, three runs per point: one run varies by about 10 %, so each point now keeps the highest peak measured so far. About two thirds of the cells rose, most by under 10 %, a few by up to 25 %; with a 1 GiB budget 500 series now get 180 days instead of 270, every other window choice stays. (#169)
- Admin GUI: MCP roles has two tabs, Roles (the built-in roles) and xomtra.Reader (what the Reader does not see); the old address /reader leads there. (#173)
- Docs name the new admin pages; the backup note of the add-on recommends its own machine with Docker on Linux for backups of the whole history. (#174)
- In `auto` the add-on's worker stops the nightly analysis once it uses more memory than its budget (ADR 078), checked every second, which lowers the risk that the analysis takes the memory of Home Assistant; the run is retried one window shorter. A fixed window runs without this limit. Only a run out of memory in the correlations (or before its first step) is retried; out of memory in the catalog profile, the outside temperature or the anomalies is a failed run without a retry, since a shorter correlation window does not help there. The run record names the step (`phase`). When the stored settings cannot be read, the budget of the environment applies, also to a fixed window. (#180)

### Fixed

- The peak memory of the nightly analysis (`peak_rss_mib`) included the memory of the worker that started it, so the window could shrink without need; it is now the analysis process's own peak. (#180)

### Security

- The time zone chosen in the admin GUI is set or removed only through one checking database function, `setup.time_zone_choose()`, that the admin GUI's role alone may call, and the change goes to the audit log. The ingest still records which time zone is in effect, but a record of source `admin` must match the stored choice, so it cannot set or change one. Names that are files of the zone directory but no time zone (`localtime`, `posix/…`, `right/…`) are refused in the database too (ADR 108). (#141)
- The Home Assistant client refuses every command outside a fixed read allowlist before sending it (`subscribe_events` only for `state_changed`); xomtra no longer relies on its callers to stay read only (ADR 107). The test helpers that create users and tokens in a throwaway Home Assistant are no longer part of the images. (#154)
- Docker compose: each service reads only its own file of the secrets volume. The MCP server and the admin GUI run as their own users, so the MCP server cannot read the settings key that decrypts the stored Home Assistant token, nor the admin keys (ADR 107). (#159)
- Admin GUI: the old addresses of moved pages (/access) redirect only after the role check, so another role gets 403 and not the new address; the sign-ins of the Claude connector are listed on MCP tokens for admins only. (#165)
- Admin GUI: every other role than Admin sees only the item My token, with the form and its own tokens; no admin texts, links or role choice. (#167)
- Home Assistant add-on: the MCP server runs as its own user (uid 10003, as in compose) and reads only its own secrets file (the worker and the admin GUI share a user and so can read each other's), and the services no longer inherit the container's environment (no `S6_KEEP_ENV`). The MCP server gets neither the Supervisor's token nor the Postgres superuser password nor the admin keys, and cannot read them from files or from other processes (ADR 107). The MCP server refuses to start when it can read another service's secrets file. (#171)
- The MCP server can no longer write the lake, also without DuckDB's read-only mode: it signs in to the DuckLake catalog as the role `ducklake_reader` (`SELECT` only) and, in compose, to the object storage with an identity that may only read and list (ADR 107 point 2). The catalog owner's password and the write keys of the object storage are no longer in its secrets file. (#175)
- Docker (compose): SeaweedFS's master, volume server and filer, which have no authentication, listened on the internal network of the stack, so any container there (including a compromised MCP server) could write or delete lake files without keys. They now listen on the SeaweedFS container's loopback only; the stack's network reaches only S3. Roles no longer connect to the databases `postgres` and `template1`. (#175)

## 0.12.1 - 2026-11-30

### Security

- News channel: new pinned signing keys k1 `FBA6C10B9D1BA21C` and k2 `016B73492BEE2142`. The keys pinned in 0.12.0 were replaced before any news file was signed with them, so 0.12.0 shows no news; upgrade to receive them. (#148)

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

Older versions: https://github.com/xomtra/xomtra/blob/main/CHANGELOG.md
