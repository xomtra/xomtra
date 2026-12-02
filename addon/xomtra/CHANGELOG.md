# Changelog

## 0.14.0 - 2026-12-02

### Upgrade notes

- Upgrade note: After the upgrade the admin GUI starts downloading the signed news once a day, the first time 1 to 24 hours after the start. To keep it off, set `XOMTRA_NEWS=false` in `.env` before upgrading (compose), or switch off the add-on option `news` right after the upgrade, within that first delay. (#162)
- Upgrade note: Docker Compose with Home Assistant sign-in (not the add-on, where Home Assistant's own sign-in decides): Home Assistant users without two-factor authentication can no longer sign in to the admin GUI after the upgrade: turn it on in the Home Assistant profile (Security → Multi-factor authentication modules). `XOMTRA_HA_REQUIRE_MFA=false` turns the check off for the admin GUI and the Claude connector, which is a security risk (see docs/setup/docker.md, step 4). (#193)
- Upgrade note: The run record of the analyses (`catalog.analysis_run` in the lake) gets five columns (`series_candidates`, `budget_mib`, `estimate_mib`, `safe_mib`, `over_safe_limit`), added by the first analysis run after the upgrade; records of earlier runs keep them empty. The box *Analysis limits* shows from the existing records right away (windows and dropped series); the budget, the estimate and the memory warning appear after the first nightly run on the new version. (#199)
- Upgrade note: Migration `audit/0008` adds the table of the switches of the card News; without a row both stay on, as before. The channel can now also be turned off on the Overview. (#203)
- Upgrade note: The audit database gets migration 0007 (the end of connector sign-ins, ADR 098); as with every schema change, make a backup first. A sign-in of the Claude connector older than 30 days ends at the upgrade when the admin GUI has not read Home Assistant's user list within the last day (its Home Assistant token has no administrator rights, or the admin GUI was not running): the user connects the connector again. (#204)
- Upgrade note: The audit database gets the migration `0006_connector_user_seen` (new functions, changed grants of the MCP server's role and a column `role_seeded` on `access.entra_user`; existing rows keep their role); as with every schema change, back up first. With Entra ID, a user who first signs in through the Claude connector waits for a role until their first sign-in to the admin GUI (which takes over their app role) or until an admin gives one on the page Users. An HA user who became an administrator in Home Assistant, or was reactivated there, gets that in xomtra at their next sign-in to the admin GUI or with the next listing of HA's user directory. (#205)
- Upgrade note: Docker: if your LAN (or the computer you open the admin GUI from) uses addresses from 172.16.0.0/12 and you did not set `ADMIN_CIDR` and `LAN_CIDR` in `.env`, add your LAN's range to both before the upgrade; the defaults no longer include that range. In the public mode, set `ADMIN_CIDR` to your admin machine's network only. (#205)
- Upgrade note: Docker: installations set up from `.env.example` have the old default `LAN_CIDR=10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 fc00::/7` written in `.env`, which the new default does not replace; unless your LAN uses addresses from 172.16.0.0/12, remove `172.16.0.0/12` from that line. (#205)
- Upgrade note: The lake schema goes to version 2 (`0002_result_time_zone`): `catalog.finding`, `catalog.finding_weekly` and `catalog.analysis_run` get a `time_zone` column, added by the init step (`ducklake-init`, the add-on's `init-databases`) before the services start. Results of earlier runs keep it empty. As with every schema change, take a backup before the upgrade (docs/setup/backup.md); an older version refuses the migrated lake. (#224)

### Added

- `python -m hacore.synthetic.anomaly_eval` reports the conditions of Gate β point 2 (ADR 079): a household bootstrap interval of the false anomaly rate, the rate per archetype and season, and the recall by event size with and without the weather rule; `--check` fails unless they hold. The validation workflow has a manual job for the preregistered gate measurement (400 households). (#195)
- Docs: [troubleshooting](docs/setup/troubleshooting.md) with common problems, the diagnostics, and a copy-paste block that saves the last 24 hours of the Docker Compose log with tokens, passwords, addresses and entity IDs replaced and the audit lines left out. The bug form points to it. (#198)
- The admin *Overview* says what the analysis leaves out (ADR 078): a box *Analysis limits* when the correlation window is shorter than a year or series were left out (windows, history in the lake, why, how to make the window longer), a warning while the memory budget or a fixed window exceeds 25 % of the host's RAM (also on *Analysis parameters*), a sentence that anomalies are reported for the last 7 days only and a missing one does not mean that nothing happened, and one that more of them are false in winter and when the heating season starts or ends (the usual week is not yet adjusted for the outside temperature; ADR 079). (#199)
- Docs: [known limitations](docs/known-limitations.md) of the pre-beta, and how to run xomtra [together with ha-mcp](docs/setup/with-ha-mcp.md) or the built-in MCP server of Home Assistant in one AI client, including what does not carry over to the other server (read only, roles, guidelines, audit). (#202)
- The Overview has a card News: exactly what the channel sends, the last attempt and the news for this version and edition as plain text (links only to xomtra.com, github.com/xomtra and www.home-assistant.io). An admin can turn the channel or only the anonymous count off there; `false` in the configuration still wins and cannot be turned on in the admin GUI. Every change is written to the audit. (#203)
- The card News has a button "Check now": it brings today's next download forward, with the same rules as the scheduled one (at most 4 requests a day, audited). (#215)

### Changed

- Anomalies and change points flagged `weather` (the outside temperature moved at the same time) are reported only with a stronger effect: an anomaly from a peak |z| of 6, a change point from a shift of 3 long-run deviations (ADR 079). A warm or cold spell no longer brings a row of small indoor anomalies; the run counts the findings held back (`weather_held` in its significance statistics). (#195)
- `python -m hacore.public.crosshouse` counts anomalies per series-week of the scanned week, as the nightly run reports them (ADR 079); the rate over the whole grid, the former `anomalies_per_100_series_weeks`, is now `anomalies_per_100_series_weeks_of_grid`. (#195)
- A correlation run without an analysed presence entity (person, device tracker, zone, presence sensor) now reports low confidence, in `get_findings` and the admin GUI, with a note that xomtra does not estimate the occupancy (ADR 099). (#199)
- Anomalies compare a recent hour with the usual week whose level follows the last 14 days of the series (ADR 117): the shape of the week still comes from 56 days. At the end of a seasonal trend (spring, autumn) rising indoor temperatures or PV power are no longer reported as anomalies; on exploratory synthetic households the false anomalies fell from 1.23 to 0.76 per 100 series-weeks (the preregistered gate measurement follows). A deviation that has lasted more than two weeks is no longer an anomaly: within 30 days it is reported as a change point, an older one by neither. (#200)
- An anomaly that comes after a reported change point of the same series and deviates in its direction is no longer reported separately (ADR 118): the user sees the event once, as the change point (e.g. the heating turning on in autumn). An anomaly in the other direction stays, flagged `level_shift`. On exploratory synthetic households the false anomalies fell from 0.76 to 0.69 per 100 series-weeks, the worst cell from 2.51 to 1.61 (the preregistered gate measurement with new seeds follows). (#201)
- The guide for access from the internet explains how to create the Cloudflare API token (Zone DNS Edit and Zone Read, one zone), save it to `.env` without it showing on screen, check it and rotate it. (#218)
- The guide for access from the internet explains `CLAUDE_IP_RANGES`: where Anthropic publishes the outbound ranges, the current values and a block to update them. (#219)
- Docs: how to switch a running installation to Entra ID sign-in (local access: admin GUI only, redirect `/admin/auth/callback`), and how to find the directory of the running installation before editing `.env`. (#220)
- The note on MCP tokens and on Connect clients in the public access mode no longer points to docs/setup/local-access.md when the admin signs in with Entra ID. (#221)
- Analysis results keep the time zone they were computed in (ADR 108): findings, weekly snapshots and run records record it, `get_findings` and `get_weekly_summary` name it as `computed_in_time_zone` where it differs from the current zone, and the admin page *Findings* shows it with a warning. Nothing is recomputed when the zone changes; the next nightly run computes the findings in the current zone. (#224)
- Docs: the add-on guide lists `analysis_memory_budget` and no longer mentions a virtual appliance; the Docker requirements match the website (amd64, 4 GB RAM with 8 GB recommended, 20 GB SSD); local access points to the right install steps. (#226)
- Release channels: the image tag `latest` and the latest GitHub release now move to a stable release only after it ran 24 hours on the `beta` channel and passed the staging run with a replayed synthetic household (ADR 103); until then a new stable release is available as `X.Y.Z`, `X.Y` and `beta`. Installations that pin `X.Y.Z` or a digest, as the docs recommend, are not affected. (#238)

### Security

- The admin GUI downloads the signed news file from `news.xomtra.com` once a day, at a random time; only the admin process connects. The request carries only the version and edition and at most once a day an anonymous count mark. `XOMTRA_NEWS=false` (add-on option `news`) turns the channel off, `XOMTRA_NEWS_COUNT=false` (`news_count`) only the count mark. The configuration and every attempt are written to the audit. (#162)
- Sign-in to the admin GUI with a Home Assistant account now requires two-factor authentication turned on for the user in Home Assistant, like the Claude connector (`XOMTRA_HA_REQUIRE_MFA`, default `true`, ADR 115). xomtra checks that the user has a multi-factor module enabled; whether Home Assistant asked for the second factor at this sign-in is Home Assistant's decision (its trusted networks provider skips it). In the Home Assistant add-on Home Assistant's own sign-in decides; with Entra ID the tenant does. (#193)
- News are shown in the admin GUI only as escaped plain text; only `https` links to xomtra.com, github.com/xomtra and www.home-assistant.io with a plain path become links. The switches of the card News (role Admin) can only turn the channel off further: `false` in the configuration always wins, and a change is written to the audit (`admin:news_setting`) before it takes effect. The new table `news.setting` is readable only by the admin role. (#203)
- A sign-in of the Claude connector with a Home Assistant account ends 30 days after it started at the latest while xomtra does not see Home Assistant's user list (its Home Assistant token has no administrator rights); with the list it still lasts `XOMTRA_SESSION_DAYS` (180 days by default). A user removed or deactivated in Home Assistant therefore loses the connector within 30 days, even when nobody disconnects them (ADR 098). (#204)
- Narrower database privileges of the MCP server on the list of users: the Claude connector only records who signs in (a new user with Home Assistant's admin flag of that sign-in, the name and the time); for a known user it can lower the admin flag but not raise it or make a deactivated user active again. Raising the admin flag and the activity come only from the admin GUI and Home Assistant's user directory, and the first role of an Entra user from the app role at the first sign-in to the admin GUI. (#205)
- Docker: the default `ADMIN_CIDR` and `LAN_CIDR` no longer include 172.16.0.0/12, where Docker puts its own networks. In the public mode, the docs now ask to set `ADMIN_CIDR` to the admin machine's network only. (#205)
- `ai-review` lets a high finding pass only when the maintainer's account acknowledges it for the exact commit (verified through the GitHub API) and classifies each finding. (#212)
- "Check now" on the card News (role Admin) is written to the audit before anything is attempted, cannot bypass `XOMTRA_NEWS=false` or the switches of the admin GUI, and adds no request once today's attempts are over. xomtra writes nothing to Home Assistant: a notification there is postponed until after the beta. (#215)
- The attempt claims its slot in one transaction with the stored schedule: two admin processes on one database (a restart overlap, two containers) also stay within the daily limit; an unreadable schedule before an attempt means no attempt. (#215)
- The Caddy image (`xomtra-caddy`) now ships OpenSSL 3.5.9-r2 (`libcrypto3`, `libssl3`), which fixes CVE-2026-124709 (denial of service through a memory leak in QUIC). The rebuilt package layer also brings zlib 1.4, zstd 1.6.0, busybox and apk-tools 3.0.11. (#216)
- Docs: Caddy is published on an IPv4 address (`XOMTRA_HTTPS_BIND`), and how to check that the stack's Docker networks lie outside `ADMIN_CIDR` and `LAN_CIDR`. (#223)
- `ai-review` and `pr-rules` no longer cancel the run of another event, so a review cannot leave a cancelled check that blocks the merge; `ai-review` shows the review rounds and their budget. (#229)
- The check `pr-rules` fails when a pull request adds or changes a workflow whose job could report a required check (such as `ai-review`) outside that check's own workflow, so a job of the same name cannot fake it. (#232)

## 0.13.1 - 2026-11-30

### Upgrade notes

- Upgrade note: Statistical analysis parameters stored in the admin GUI before this version (for example a target q or a z threshold) are no longer applied: the analysis uses the defaults again, or the `XOMTRA_*` environment variable where one is set. The history of the admin page shows them as no longer applied. (#186)

### Added

- `python -m hacore.synthetic.anomaly_eval` measures false anomalies on synthetic households without events (per 100 scanned series-weeks, by season and archetype) and the recall of inserted spikes, dropouts, drifts and level shifts; the nightly validation reports it (Gate β point 2). (#182)
- Admin GUI: **Download diagnostics** on the overview, and `xomtra-admin diagnostics`, save a JSON file for a support request: versions, memory and disk, operational settings, whether Home Assistant is reachable and the state of the Data Lake. It holds no tokens, passwords, addresses, users, entities or values, is sent nowhere, and is for admins only (ADR 114). (#189)

### Changed

- The Docker Compose guides (install, upgrade, backup, uninstall) are copy-paste blocks that run from any directory with nothing to fill in: the install goes to `~/xomtra`, the upgrade finds the installation and the latest version itself and checks that every xomtra service runs it, and the uninstall either only stops xomtra or, after typing `DELETE`, deletes it with its data. (#185)
- The upgrade block replaces every `XOMTRA_*_IMAGE=` line in `.env` with the pins of the new release, also pins set on purpose. (#185)
- The admin page *Analysis parameters* sets only operational settings: the window, anomalies on or off, findings kept, display of structural relations and the time zone (ADR 113). The statistical parameters (target false discovery rates, z thresholds, minimum |r|, coverage, lags, windows of the methods, the method) and their *Preview* are gone: the analysis core is fixed and calibrated. (#186)

### Fixed

- The nightly correlations no longer fail with "Unknown TimeZone ''" when `XOMTRA_TIMEZONE` is not set (the add-on, and compose without it) and the lake has hourly statistics: counting the series before the run now uses the effective time zone (ADR 108). The bug came with 0.12.0. (#188)

### Security

- The diagnostic bundle is built from a fixed allowlist of fields; any other field fails the download. Each download is written to the audit log (ADR 114). (#189)
- The Home Assistant client no longer logs WebSocket frames, so the authentication frame with the access token stays out of the log also with `XOMTRA_LOG_LEVEL=DEBUG` (found by the negative tests of the diagnostics). (#189)
- The page *Connect Home Assistant* sends the stored Home Assistant token only to the stored address. A changed address needs the token typed again, so an admin of xomtra who is not an administrator of Home Assistant cannot send the long-lived token elsewhere. A refused connection on that page is now audited with its address, never with the token. (#192)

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

Older versions: https://github.com/xomtra/xomtra/blob/main/CHANGELOG.md
