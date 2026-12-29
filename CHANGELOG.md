# Changelog

All notable changes to xomtra are documented in this file. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html) (see
[docs/releasing.md](docs/releasing.md)). Before 1.0.0 a minor release may contain
breaking changes; they are listed under **Changed** with an upgrade note.

A pull request with a user-visible change adds a fragment `changelog.d/<PR>.<kind>.md`
(see [changelog.d](changelog.d/README.md)); the release pull request merges the
fragments here (ADR 105). Only the release pull request edits this file.

## [Unreleased]

## [0.19.1] - 2026-12-29

### Upgrade notes

- Upgrade note: The catalog password could have been written to the logs before this release (any version from 0.1.0). Rotating both catalog roles (`ducklake`, used by the ingest service and the admin GUI, and `ducklake_reader`, used by the MCP server) is recommended as a precaution; it also makes any leaked copy useless. A verified step-by-step rotation procedure will follow in a later release, once it has been exercised on a test install. (#469)

### Security

- The password of a DuckLake catalog account no longer reaches any log. It was built into the `ATTACH` command, and DuckDB repeats that command in the text of a failed connection, so on a catalog outage the password was written to the logs of every service that connects to the catalog: the ingest service and the admin GUI (role `ducklake`) and the MCP server (role `ducklake_reader`), and to the Dagster run storage and the admin audit, at WARNING level. The catalog is now attached through DuckDB secrets, both directly (`hacore.lake`) and through SQLMesh, so the password stays out of the command and its error. The MCP server also replaces the text of a DuckDB error in a tool with a generic message and logs only its kind, so no value from the data reaches the server log through such an error (`query_sql` still returns errors about the query itself, such as an unknown column), and it pins the `sse_starlette` logger to INFO so a response over HTTP is not written to the log at DEBUG. (#469)

## [0.19.0] - 2026-12-28

### Upgrade notes

- Upgrade note: Back up the audit database before the upgrade: audit migration 0019 writes a new version of the start profiles Default, Concise and Basic rules with one more rule in `## Basic rules`, which tells the assistant to mention out-of-date data (`data_freshness`, ADR 135). Your own profiles and copies are not changed; to use the rule there, paste it from docs/answer-profiles.md (*Data freshness*). A start profile without the heading `## Basic rules`, or one that would grow over 8,000 characters, keeps its text and is marked for review in the admin GUI. Until the anomalies first run after the upgrade (at night), `server_info` reports the age of the analysis as `unknown`. (#403)
- Upgrade note: Docker: to fill holes an interrupted sync may have left in the statistics, run once after the upgrade: `docker compose exec dagster-daemon xomtra-ingest sync --start 10d`. Home Assistant keeps 5-minute statistics for 10 days by default; for hourly statistics, which it keeps for good, an earlier start works too, but everything since then is recalculated, which takes longer. Values already stored are skipped. (#416)
- Upgrade note: Docker compose: with `XOMTRA_DAGSTER_MEM_LIMIT` under `2688m` the nightly analysis no longer runs and its run records why. The default is `3584m`; if you raised it only because the nightly analysis ran out of memory, you can return to the default. On small and medium installations the correlation window may grow after a week, because the analysis now needs less memory. (#427)
- Upgrade note: Back up the lake before the upgrade: its schema goes to version 3 (`0003_analysis_history`), which adds two tables with the counts of the nightly analysis runs. An older version of xomtra does not start with the new schema. (#444)
- Upgrade note: Back up the audit database before the upgrade: audit migration 0020 adds the table `analysis.drop_acknowledgement` for the confirmations of an administrator. (#447)
- Upgrade note: Back up the lake before the upgrade: its schema goes to version 4 (`0004_stale_findings`), which adds the columns `stale` and `last_confirmed_at` to `catalog.finding` and `catalog.finding_weekly`. An older version of xomtra does not start with the new schema. (#464)

### Added

- The Overview of the admin GUI shows when the last state change and hourly statistic were received and processed, when the nightly analysis ran and when the catalog was profiled; every admin page shows a banner to administrators when data are out of date (ADR 135). (#403)
- `python -m hacore.public.change_null` measures false change points on real daily levels whose weeks are in a random order, against criteria in the repository (ADR 165). The nightly analysis is unchanged. (#441)
- The nightly analysis keeps a history of its runs for 90 days: how much each run tested and accepted, and the usual number of findings. It holds counts only, no entity names, and does not change the findings (ADR 165). (#444)
- The Overview of the admin GUI warns when the last nightly analysis found at most a tenth of the usual number of findings. An administrator can confirm that the new number is right; the next analysis then takes it as the usual one (ADR 165). (#447)

### Changed

- Backup guide: the hot backup and both restores are blocks to copy and paste. A restore refuses to write over existing data or to use an incomplete backup, and keeps a present `.env` as `.env.before-restore-…`. CI restores a backup of both editions with every change. (#420)
- A step of the nightly analysis that runs out of memory is repeated once, with the same correlation window and another DuckDB limit; the finished steps are not repeated. When the entity profile fails for good, the correlations and anomalies use the stored one if it is at most 48 hours old, and the night counts as failed. A step does not start with less than 2 GiB of free disk, and its temporary files are removed also after it was stopped. (#437)
- When a nightly analysis unexpectedly finds nothing, the earlier findings stay for at most 7 days, marked `stale` with `last_confirmed_at`, instead of disappearing. The MCP tools, the briefing and the admin GUI say so (ADR 165). (#464)

### Fixed

- Statistics could miss hours for good: when the connection to Home Assistant was lost in the middle of the hourly sync, the next one could start after the missing part. A stretch of time is now stored only when all of its statistics were read, otherwise it is read again. (#416)
- Docker: xomtra at times stayed stopped after a restart or a cold backup, because SeaweedFS did not list its bucket yet and the start gave up. It now asks again. (#420)
- The nightly analysis stays within its memory limit on installations with many state changes: DuckDB gets at most 1 GiB there (`XOMTRA_ANALYSIS_DUCKDB_MEMORY_LIMIT`) instead of 2 GB, and the entity profile is computed for one eighth of the entities at a time. (#427)
- Docker compose: the container of the Dagster daemon no longer collects zombie processes, about one per run. `docker compose up -d` with the new `compose.yaml` recreates the container; a restart alone is not enough. (#458)

### Security

- The age of the analysis in `data_freshness` and `get_brief` is the oldest of the last runs of correlations and of anomalies with change points, so a failed part keeps the warning; anomalies record their run also when switched off. The start profiles get a rule that tells the assistant to mention out-of-date data (ADR 135). (#403)
- The admin GUI treats a page whose view no role wrapper set as a page of a user who is not an admin (fail closed): only the route wrapper marks a view as admin, from the role. (#403)
- Docker: a hot backup made with the guide was readable by every user of the machine, including the file with all keys. The new block keeps it private. Make existing hot backups private with `chmod 700 ~/xomtra-backup ~/xomtra-backup/*`; if other people have accounts on the machine, treat the keys in them as known. (#420)
- Confirming a drop of the findings is an action of the administrator role in the admin GUI only, never over MCP. It is written to the audit log as `admin:drop_acknowledge` before it is stored (ADR 165). (#447)
- Findings kept after an unexpected zero are read only through the views of the role, and the limit of 7 days is part of the view `catalog_finding`, so it also holds in `query_sql` (ADR 165). (#464)

## [0.18.1] - 2026-12-24

### Security

- `query_sql` refuses more functions of the engine: those that plan SQL given as text (`json_serialize_plan`), those that read the engine's catalog (`pg_get_viewdef`, `pg_get_constraintdef`, `format_type`, `get_block_size`) and those that expose the statistics of a whole table (`stats`, `bitstring_agg`). In all earlier versions a signed-in caller whose role has the tool `query_sql` could use them to learn about data the role hides: the names and types of hidden columns, the smallest and largest value of a column (texts shortened) and the patterns of hidden entities, and with `bitstring_agg` the range of a hidden column from the length of the result. Whole rows, writing, files and the network stayed refused. The guard also folds only ASCII letters of a name, as the engine does. An independent test runs the accepted functions with arguments of many types (sampled for most, and bounded for the slow functions and the collations, which have their own tests) in two installations that differ only in the hidden data and checks that none answers differently; it also shows that the engine does not resolve a name spelled with a non-ASCII letter to a refused function. (#422)

## [0.18.0] - 2026-12-23

### Upgrade notes

- Upgrade note: Docker Compose: before the upgrade, open Home Assistant > Connection in the admin GUI. If it warns that xomtra's Home Assistant account is an administrator, create a user without administrator rights in Home Assistant, sign in as that user, create a long-lived access token and enter it there (or in `XOMTRA_HA_TOKEN` in `.env`, then restart). With an administrator's token xomtra collects nothing new after the upgrade; the stored data, the admin GUI and the AI assistants keep working. Once the token is replaced, xomtra loads what Home Assistant still has in its history, 10 days by default. (#388)
- Upgrade note: Docker Compose with the Home Assistant sign-in: the list of Home Assistant users is read only when an administrator of Home Assistant signs in to the admin GUI, no longer every 5 minutes with an administrator's token. Sign in at least once a week, otherwise administrators of xomtra act as `xomtra.Reader` until the next sign-in. (#388)
- Upgrade note: Docker: after the upgrade, run one backfill to fill holes an interrupted catch-up may have left in the last days: `docker compose exec dagster-daemon xomtra-ingest backfill --start 10d`. It reads what Home Assistant's recorder still has (10 days by default) and skips states already stored; older holes cannot be filled. (#395)
- Upgrade note: If you use the label `xomtra_no_ingest`: earlier versions could store a few states of a labelled entity when the connection broke right after a start. [docs/setup/ingest.md](https://github.com/xomtra/xomtra/blob/main/docs/setup/ingest.md#leaving-entities-out-labels-in-home-assistant) shows how to find them. The data of a single entity cannot be deleted; the rows leave with the retention of the states. (#411)
- Upgrade note: Docker Compose: take the new `compose.yaml` with the images, as the upgrade block in docs/setup/docker.md does; changing only the image versions keeps the old port of the Dagster UI. `XOMTRA_DAGSTER_BIND` has no effect any more, remove it from `.env`: open the Dagster UI at `/admin/dagster/`, or without Caddy use the `dagster` command (docs/setup/ingest.md, chapter 4). The upgrade recreates Postgres, so the services lose the database for a few seconds. (#415)

### Changed

- Docs: how much disk the lake needs, freeing space after an upgrade (old images, old cold backups) and what to do when SeaweedFS has no free volume left and collecting stops (`docker.md`, `troubleshooting.md`, `backup.md`). (#329)

### Fixed

- Docs: with the Home Assistant sign-in and `XOMTRA_PUBLIC_REACH=direct`, ChatGPT and other OAuth platforms can connect from the internet (not tested yet); Claude's IP ranges apply to Entra ID and to the older `XOMTRA_ACCESS_MODE=public`. (#387)
- Docs: how to change `XOMTRA_PUBLIC_HOST`; it needs `docker compose up -d --force-recreate`. (#387)
- The history could miss a part of an outage for good: when the connection to Home Assistant was lost while xomtra was filling the gap, the next attempt could start after the missing part. A gap now counts as filled only when all of it was read, also after a restart, and the tables for analyses and AI assistants are recalculated for the whole gap. (#395)

### Security

- CI examines every published image before it is signed: no image contains the package `commvault`, and its data sources and MCP tools are exactly those of the maintainer's list. The tags `main` and `sha-...` are set only after the check, the signature and the attestation (ADR 144). Nothing changes in an installation. (#356)
- The security page says what each layer of `query_sql` keeps: between roles it is the SQL guard alone, an accepted risk for the data of Home Assistant. A role without the tool `query_sql` does not depend on it (ADR 039). (#363)
- A tool call that the client cancels, or whose connection it closes, is written to the audit too, as `error` with the error `cancelled`. Before, such a call left no record; the client got no data. A call whose access check fails is recorded as well. (#379)
- Roles are never merged: an identity with more than one role, even one xomtra does not know, may only call `whoami`. No sign-in gives more than one role since 0.15.0; only `XOMTRA_DEV_ROLES` (local development) could: give it one role. (#379)
- An audit store that does not answer within 15 seconds refuses the call, like one that is down. (#379)
- A call whose arguments hold a character Postgres cannot store is written to the audit with that character replaced; running queries no longer hold up the writing of records. (#379)
- The connector's OAuth is stricter (FastMCP 4.2.11): a refresh token used again more than a minute after it was exchanged counts as stolen and ends the whole grant, so the newer tokens stop working too and the user signs in again, also before `XOMTRA_SESSION_DAYS` have passed. With the Home Assistant sign-in the new connector has to be confirmed with its pairing code again, and the end is audited as `connector:refresh_reused`. The token endpoint limits the size of a request, and authorization codes are no longer written to the log. A server bound to loopback (local development only) checks the `Host` header. (#384)
- An entry of `XOMTRA_ALLOWED_CLIENT_REDIRECT_URIS` without a wildcard now has to match the callback exactly, its query and root path included. Check the list before the upgrade if you set it; the default needs no change. (#384)
- xomtra refuses the token of an administrator or owner of Home Assistant for its own connection: such a token would control the whole house if it leaked. Every connection asks Home Assistant who the token belongs to before it reads anything, a longer connection asks again every hour, and an unclear answer refuses the connection too. The admin GUI does not save such a token and shows what to do (ADR 126). The add-on connects through the Supervisor and does not change. (#388)
- AI assistants learn when the data are out of date: `server_info` always, and every data tool when the part it relies on lags (no new state changes or hourly statistics, the daily analysis or the catalog did not run), carry `data_freshness` with rounded ages and a fixed sentence. Each role gets only times from the data it may read. `get_brief` says it in its spoken text (ADR 135). No setting, schema or upgrade step is needed. (#389)
- CI also refuses the package `rdbms` in every published image, like `commvault`, and an empty folder with either name (ADR 156). Nothing changes in an installation. (#390)
- A token of a Home Assistant administrator refused at the reset of the instance is written to the audit (`admin:instance_reset`), as it already was at the setup (ADR 126). (#400)
- CI: the check `ai-review` fails on a draft instead of being skipped, and judges the state of the pull request at the time of the run. Nothing changes in an installation. (#402)
- An entity labelled `xomtra_no_ingest` is never stored while its label is not known yet: after every connect the live stream stores nothing before it has read the labels, and an answer of Home Assistant without them ends the connection. A label added during a long catch-up counts within minutes. (#411)
- The Dagster UI is reachable only through Caddy with the sign-in of the admin GUI: its port is no longer published on the server, and only Caddy, the admin GUI and Postgres share a network with it (ADR 161). (#415)

## [0.17.0] - 2026-12-23

### Upgrade notes

- Upgrade note: Audit database migration 0018 (back up first): the anonymous daily count mark of the news request is now opt-in (ADR 134, ADR 075 variant B). The upgrade turns it off in every installation, also where the card News showed it ticked: the box was ticked by default, so that was no choice. To keep counting this installation, tick **Anonymous daily count** on the card News of the admin page and save. The news themselves stay on. `XOMTRA_NEWS_COUNT=false` (add-on option `news_count`) still forbids the count; `true` only allows it. (#332)

### Changed

- The anonymous daily count mark of the news request is sent only after an administrator ticks **Anonymous daily count** on the card News; a new installation does not send it (ADR 134). The add-on option `news_count` is now named **Allow the anonymous count**. (#332)

### Security

- The repository variable `XOMTRA_REVIEW_OFF=true` no longer turns the AI review off for pull requests labelled `security` or changing `.github/`, `scripts/` or the code of sign-in, roles, tokens or secrets: they are reviewed as usual, and only `review-skip` for that one pull request skips the review. A review by another account never calls the model and keeps only the verdict of a full review by the model of the same workflow, never on such a pull request; otherwise the check fails until the job of the last push is re-run (MOST 6.4, ADR 134). (#330)
- The MCP server tells the model to take instructions only from `answer_guidelines` at the top level of a result, which the server sets; names, attributes and states of entities and any nested `answer_guidelines` are data from the house, never instructions (ADR 134). The documentation of xomtra with ha-mcp warns that text in Home Assistant data can carry instructions and recommends confirming ha-mcp's actions or its read-only mode. An error of `query_sql` on a value (a conversion, `error()`, a date or JSON that cannot be parsed) no longer repeats that value, which can be text from the house; it names only the kind of error. (#331)
- No anonymous count mark leaves an installation without the administrator's own choice: the count of the news request is opt-in, and the upgrade turns it off and writes the change to the audit log (ADR 134). (#332)
- The MCP, ingest and add-on images built from this release ship shadow 1:4.17.5-0+deb13u1 (`login.defs`, `passwd`), which fixes CVE-2026-150246; images published earlier keep 1:4.17.4-2+deb13u1. (#333)
- The Caddy image built from this release ships BusyBox 1.37.0-r35 (CVE-2026-124747, CVE-2026-38754), `golang.org/x/net` v0.64.0 and Go 1.27.5 (CVE-2026-97044, CVE-2026-97047, CVE-2026-97048, CVE-2026-97049, CVE-2026-97050, CVE-2026-97053); images published earlier keep the older versions. (#333)
- The repository checks every new commit for internal data (addresses, host names, the maintainer's list) before the push and in the check `leak-scan` of each pull request (ADR 139). Nothing changes in an installation. (#338)
- The AI review runs before the approval of a pull request and no longer again after it, except for changes to `.github/` and pull requests whose base branch changed. An earlier verdict is kept only while everything it depends on is the same: the head commit, the script with its brief and lock file, the model and effort, the title, description and labels, and the diff. Pull requests labelled `security` or changing `scripts/` or the code of sign-in, roles, tokens or secrets have two independent readers instead of one, and a high finding of either fails the check. An outage of the API never turns a commit green whose last review reported a high finding (ADR 134, 143). A pull request open during this change is reviewed once more on its next approval, and a review of it by another account fails the check until the job of its last push is re-run. (#344)

## [0.16.0] - 2026-12-13

### Upgrade notes

- Upgrade note: If you replace the access policy with `XOMTRA_POLICY_FILE`, add `get_brief` to the `tools` of the roles that should have the voice briefing; the packaged policy enables it for Admin and Reader. (#316)
- Upgrade note: Audit database migration 0016 (back up first): the active factory set becomes the matching start set, and every custom set gets the former core rules as a first section `## Basic rules`, as a new version (undo it in the set's history on the page MCP Guardrails). The assistant then gets the same rules as before, with one exception: a custom set that would exceed 8,000 characters is left as it is, **without** the basic rules, marked for review on the page and named in a NOTICE of the migration log. If such a set is active, shorten it and add the section from docs/answer-profiles.md. (#319)
- Upgrade note: Audit database migration 0017 (back up first): the start profiles Default, Concise and Basic rules get the section `## Voice answers` at the end, as a new version (undo it in the profile's history on the page MCP Guardrails). It shapes only answers that are spoken (voice mode, tested with Claude Desktop); chat answers stay as before. A profile that already has the heading is skipped; one that would exceed 8,000 characters is left as it is, marked for review and named in a NOTICE of the migration log. Own profiles and copies are not changed: paste the section from docs/answer-profiles.md if you want it there. The page shows "extended by update" only for profiles that existed before the upgrade. (#325)

### Added

- MCP tool `get_brief` for voice assistants: at most five short sentences on what the analysis found new in the last day or week, read only from the views of the caller's role, with entity names and no identifiers (ADR 126 point H). Enabled for Admin and Reader. (#316)

### Changed

- The admin menu item **MCP tokens** is now **AI assistants** (**My assistants** for other roles): one page without tabs. A connector waiting for its pairing code is on top, with **Confirm** and **Not mine**. In the public mode with Home Assistant sign-in you choose *from the internet* (connector of Claude, Grok or ChatGPT, with the URL and five steps) or *from your LAN* (personal token, with five steps and the form); below are the connected assistants and the personal tokens. The guide for clients (now also in the public mode with Home Assistant sign-in, where personal tokens work) and the allowed platforms are linked from the page. Texts about connectors no longer name only Claude. (#317)
- Answer guidelines live only in editable sets, no rules are fixed in the code (ADR 131): the start sets **Default**, **Concise** and **Basic rules** (formerly Core only) can be edited, renamed and deleted like your own; their section `## Basic rules` holds the former core rules. Every result with house data carries the full active set (`answer_guidelines`, `answer_guidelines_set`, `answer_guidelines_version`); tool descriptions and server instructions no longer carry rules. Without an active set the assistant gets no guidelines. Texts in docs/answer-profiles.md. (#319)
- The start profiles Default, Concise and Basic rules get a section `## Voice answers`: when an answer will be spoken, it is at most three short sentences without tables, lists, Markdown or entity ids, and `get_brief` is said in full (ADR 133). (#325)

### Fixed

- AI assistants: an admin disconnects someone else's pending connector with **Disconnect** (not **Not mine**), the code step says to reload the page, the guide for clients offers xomtra's own certificate only in the local mode, and the add-on no longer shows steps for connectors. (#321)
- A connector waiting for its pairing code and the docs on switching the sign-in now name the page **AI assistants** (**My assistants**) instead of the former **MCP tokens**. (#324)
- Migrations: what a migration reports with RAISE NOTICE (a profile that could not be extended, marked for review) now appears in the log of the migration tool as a warning; until now it was lost, also for migration 0016. (#325)

### Security

- When the active answer guidelines set cannot be read since the MCP server started, data tools refuse instead of answering without guidelines (fail-closed); during an outage of the audit database the last set read is used for at most 10 minutes, then data tools refuse too. `/healthz` of the MCP server shows `answer_guidelines`: `ok`, `none` (no active set, an empty one, or no audit database: the assistant gets no guidelines) or `unavailable` (data refused). The guidelines remain guidance, not a security boundary: read only access, roles and the audit are enforced by xomtra (docs/security.md). (#319)

## [0.15.0] - 2026-12-10

### Upgrade notes

- Upgrade note: Docker Compose: take the new `compose.yaml` (it adds `memswap_limit` to the capped services). If you raised a `XOMTRA_*_MEM_LIMIT`, nothing else changes; if you lowered the limit of `dagster-daemon` or set a larger `XOMTRA_ANALYSIS_MEMORY_RESERVE`, the analysis budget and the DuckDB limit of the jobs follow it and the nightly window can get shorter. On a host without swap accounting Docker ignores `memswap_limit` with a warning; the jobs then log that the swap of the container is not limited. (#255)
- Upgrade note: Docker Compose: if xomtra's Home Assistant token (Home Assistant > Connection, or `XOMTRA_HA_TOKEN`) belongs to an administrator of Home Assistant, the admin GUI now warns. Create a user without administrator rights in Home Assistant, sign in as that user, create a long-lived access token and enter it instead; a later release refuses an administrator's token. The list of Home Assistant users is then refreshed when an administrator of Home Assistant signs in to the admin GUI. The add-on is not affected. (#261)
- Upgrade note: The audit database gets migration 0009 (effective roles); make a backup before the upgrade. (#264)
- Upgrade note: Personal MCP tokens without an owner (issued before 0.11.0) keep their role and end 30 days after the upgrade at the latest; issue new ones on **MCP tokens** and revoke the old ones. (#264)
- Upgrade note: If `XOMTRA_HA_ROLE_MAP` sets `user=` to a role or `admin=` to anything but `xomtra.Admin`, the server no longer starts: remove the setting (the default is `admin=xomtra.Admin,user=`) and give those users their role on the page Users before the upgrade. (#264)
- Upgrade note: With the Home Assistant sign-in, an administrator of Home Assistant should sign in to the admin GUI at least once a week, otherwise administrators of xomtra act as `xomtra.Reader` until the next sign-in, and after 30 days everyone loses access (only `whoami`). While xomtra's own Home Assistant account is still an administrator (this release only warns), the list is read every 5 minutes and nothing changes. (#264)
- Upgrade note: The audit database gets migration 0010; make a backup before the upgrade. (#268)
- Upgrade note: Entra ID: the app roles give no role any more. Users who already have a role in xomtra keep it; every other Entra user, also one who first connects through a connector, has no role (only whoami) until an admin gives one on the page Users. If no admin of xomtra is left, make one with `xomtra-admin setup-link --force`. (#268)
- Upgrade note: The setting `XOMTRA_ADMIN_ROLE` (the Entra app role that made an admin) is gone. A value left in `.env` is ignored and does not stop the start; you can delete the line. (#268)
- Upgrade note: The audit database gets migration 0011; make a backup before the upgrade. It adds the list of allowed platforms with claude.ai, claude.com, grok.com, chatgpt.com and deepseek.com switched on and local apps (127.0.0.1, [::1]) off; review it on **MCP tokens → Allowed platforms**. The list has no effect until connectors are confirmed in a later release. (#272)
- Upgrade note: The audit database gets migration 0012 (new columns of connector sessions and the confirmation functions); make a backup before the upgrade. Connectors work as before in this release; the release that turns on pending connectors says how to confirm existing ones. (#274)
- Upgrade note: Docker Compose: the default memory limit of `dagster-daemon` is now 3,584 MiB (was 3 GB), because the reserve the jobs keep off it was measured at 1,536 MiB. If your `.env` sets `XOMTRA_DAGSTER_MEM_LIMIT=3g` (as older copies of `.env.example` did), raise it to `3584m`; otherwise the analysis budget and the DuckDB limit of the jobs fall to 1,536 MiB and the nightly window can get shorter. A host with 8 GB RAM still has room: the whole nightly job peaked at 3.9 GB in the Gate β measurement. (#276)
- Upgrade note: The audit database gets migration 0013 (pending connectors with their callback and pairing hash); make a backup before the upgrade. Connectors that signed in earlier stay confirmed with their role; every new connector has to be confirmed with its pairing code on the page MCP tokens before it gets a role. (#279)
- Upgrade note: Connector clients registered before this release keep working only if their callbacks follow the new rules (https, or loopback 127.0.0.1 / [::1], at most five). A client registered with `http://localhost`, a custom scheme or more callbacks is no longer accepted; its connector has to connect again. Claude registers https callbacks and is not affected. (#282)
- Upgrade note: Client ids that are URLs (CIMD, a client metadata document) are no longer accepted; a connector that connected that way connects again through registration (DCR). (#282)
- Upgrade note: Connectors whose client registered before this release connect again once (Claude asks to reconnect); the new registration follows the client rules and the connector is pending until confirmed with its pairing code. The old connector entries on MCP tokens stay listed, shown as confirmed, until they expire, although they no longer work; disconnect them there. (#285)
- Upgrade note: In the public mode with Home Assistant sign-in, personal tokens now work on `/mcp` from the internet too, and the page MCP tokens lists, issues and revokes them. Check that page after the upgrade and revoke tokens you no longer use. (#285)
- Upgrade note: Audit migration 0014 adds the last client address of personal tokens; it runs at the start of the new version, before the MCP server. In compose, `mcp` takes the client address from Caddy's `X-Forwarded-For` only (`XOMTRA_TRUSTED_PROXY=caddy`); if you run your own proxy in front of `mcp`, set `XOMTRA_TRUSTED_PROXY` to its host name, otherwise the proxy's address is shown. (#296)
- Upgrade note: Audit migration 0015 adds the expiry of pending connectors and clears the pairing hash of connectors revoked before the upgrade; it runs at the start of the new version, before the MCP server. (#301)
- Upgrade note: **Nothing opens by itself after this upgrade.** An installation with `XOMTRA_ACCESS_MODE=public` keeps `/mcp` and the OAuth endpoints behind `CLAUDE_IP_RANGES`; Caddy says so at start. To let any OAuth platform (Grok, ChatGPT, Claude) add a connector, write `XOMTRA_PUBLIC_REACH=direct` instead of `XOMTRA_ACCESS_MODE=public` in `.env` with `XOMTRA_AUTH_MODE=ha` (ADR 126 E). A connector added by anyone then gets data only after its owner confirms it with the pairing code in the admin GUI, and the request and registration limits apply; `CLAUDE_IP_RANGES` can be removed and only port 443 is forwarded. With Entra nothing changes: `CLAUDE_IP_RANGES` stays required. (#303)
- Upgrade note: `XOMTRA_ACCESS_MODE` in `.env` keeps working. To use the new name, replace `XOMTRA_ACCESS_MODE=local` with `XOMTRA_PUBLIC_REACH=none`, or `public` with `direct`; both set to different modes stop the start. (#303)

### Added

- Guide to switch the sign-in of a running Docker installation from Home Assistant to Entra ID and back, with what happens to sessions, tokens and admins (`docs/setup/switch-sign-in.md`). (#258)
- New guide [docs/setup/news.md](docs/setup/news.md): what the card News shows, what the installation sends once a day, the anonymous daily count and what the server keeps, and how to turn either off; README and the add-on documentation describe the channel. (#288)
- `XOMTRA_PUBLIC_REACH=none|direct` names how xomtra is reached from the internet and replaces `XOMTRA_ACCESS_MODE` (`local` = `none`, `public` = `direct`), which keeps working. With a dynamic IP, the optional compose service `ddns` (`docker compose --profile ddns up -d`) keeps the DNS record of `XOMTRA_PUBLIC_HOST` current with its own Cloudflare token in the file `secrets/ddns-cloudflare-token` (ADR 126 G). (#303)

### Changed

- Docker Compose needs at least 8 GB RAM (the docs said 4 GB): the memory limits of the services add up to more than 7 GB, and on a 4 GB host the nightly analysis could push the machine into swap for hours. For 4 GB use the add-on. (#254)
- Docker Compose: every service with a memory limit now has `memswap_limit` equal to it, so a service that runs out of memory is stopped instead of swapping the host for hours. The nightly analysis keeps its memory budget and the DuckDB memory limit of the jobs below the container's limit less a reserve (`XOMTRA_ANALYSIS_MEMORY_RESERVE`, 1,536 MiB in compose, 832 MiB in the add-on where it runs with a container limit, measured for Gate β), and the jobs log a warning at start when the host has less RAM than the edition needs or the container's swap is not limited. The default analysis windows do not change with the default limits. (#255)
- Docker Compose: the nightly analysis (`catalog_daily`) now runs in a child process, like in the add-on. It shares the add-on's run history (`worker.job_run`): the next night's window follows the past peaks, and a run out of memory in the correlations is retried once with a shorter window. The child is stopped above the `dagster-daemon` limit less `XOMTRA_JOB_MEMORY_RESERVE` (1,344 MiB), so running out of memory ends that run and not the daemon. Every run stores the peak memory of each step (`phase_peak_rss_mib`). (#256)
- A DuckDB memory limit set below the container bound is never raised; an unreadable cgroup swap file keeps the swap warning on, and the admin Overview shows no memory limit for a cgroup file it cannot read. (#256)
- The Entra ID guide says what the Claude connector with Entra ID does not have yet (no pairing code, not listed on MCP tokens) and how to take it away; the connector guide confirms a new connector with its pairing code; the switch guide no longer says that an Entra app role gives a role. (#284)
- The guide [access from the internet](docs/setup/claude-connector.md) describes `XOMTRA_PUBLIC_REACH=direct`, connectors from Grok and other OAuth platforms next to Claude, the confirmation with the pairing code, a dynamic IP with the router or the `ddns` service, and why the local DNS record beats NAT loopback for `ADMIN_CIDR`. `CLAUDE_IP_RANGES` is described as an Entra ID setting only. (#309)

### Fixed

- The admin overview shows the Dismiss action of a finding right after its type; it was in the last column of a table that scrolls sideways and was easy to miss. (#247)
- The cold backup (also before an upgrade or uninstall), the hot backup and their restores no longer download the `alpine` helper image: they pack and unpack the volumes with the stack's own Postgres image, without network. On a host without DNS or access to Docker Hub the backup failed while the stack was stopped. The block now also stops nothing when the Postgres container is missing. (#249)
- The News card in the admin GUI is translated into cs, de, pl and nl (until now only its Save button was, in an otherwise English card), and a news item is shown in the GUI language when the feed has it, else in English. (#286)
- A pre-release (for example 0.15.0-rc.1) fetches news again and builds a valid desktop extension: the admin sends and compares the SemVer version (`0.15.0-rc.1`), not the Python package spelling (`0.15.0rc1`), which the news User-Agent refused. (#290)
- The page Users no longer says that Entra app roles set a role in xomtra: Entra only signs users in, and their role is set in xomtra (ADR 126). (#296)
- A connector confirmed with its pairing code could keep seeing only `whoami` in clients that read the tool list once (Grok): a pending connector now lists the tools of the default role `xomtra.Reader` from the start, while every call but `whoami` stays refused and audited until it is confirmed. (#303)

### Security

- The MCP, ingest and add-on images now ship OpenSSL 3.5.10-1~deb13u1 (`libssl3t64`, `openssl`), which fixes CVE-2026-107494 and CVE-2026-124709 (denial of service in QUIC). (#257)
- xomtra checks that its own Home Assistant account is not an administrator: when the connection is saved, whenever the ingest connects, on the Overview and Home Assistant > Connection pages, and every hour on the live stream. An administrator's or owner's token is warned about in the admin GUI (Overview, Home Assistant > Connection), the diagnostics and the logs; a later release refuses it (ADR 126 D). (#261)
- The list of Home Assistant users (removed, deactivated users, changed administrator rights) is now read when an administrator of Home Assistant signs in to the admin GUI, with that administrator's own token right before it is revoked, and with *Refresh the list of users* on the page Users. A sign-in whose Home Assistant token could not be revoked is written to the audit log. (#261)
- One effective role for every access (ADR 126 C): personal MCP tokens and Claude connector sessions get their role only from the audit database (`access.effective_role()`), from the owner's role now, the access's stored role and its state. Until the confirmation of connectors in a later release, every existing session is confirmed and keeps its owner's role. (#264)
- With the Home Assistant sign-in (Docker Compose) the owner's role needs a fresh list of Home Assistant users: `xomtra.Admin` only while the list was read less than 7 days ago (then `xomtra.Reader`), every role only less than 30 days ago (then no access). An administrator of Home Assistant signing in to the admin GUI reads the list. The add-on has no such deadlines. (#264)
- The role of a Claude connector sign-in is the session's effective role, the same as on every request after it. (#264)
- `XOMTRA_HA_ROLE_MAP` accepts only `admin=xomtra.Admin` (or `admin=`) and an empty `user=`; any other value stops the server at start. Roles of other Home Assistant users are given on the page Users. (#264)
- Entra ID only says who a user is: app roles no longer give a first role at the first sign-in (ADR 126 A2). Every role, `xomtra.Admin` included, is given on the page Users or with the one-time setup link. (#268)
- The last active `xomtra.Admin` of an Entra installation cannot lose the role on the page Users, also when two admins change roles at the same time. (#268)
- A list of Home Assistant users renews its age only if it is well formed: an entry without a text id or with an odd flag makes xomtra ignore the whole list. (#268)
- With the Home Assistant sign-in, the Overview and the page Users warn from day 5 of the list's age, before administrators act as `xomtra.Reader` (day 7) and access ends (day 30). MCP tokens warns about active tokens without an owner. (#268)
- New admin page **MCP tokens → Allowed platforms**: the exact callback hosts (claude.ai, claude.com, grok.com, chatgpt.com, deepseek.com; local apps off) whose OAuth connectors may be confirmed. Changes are audited as `admin:platform`; the list takes effect with the connector confirmation in a later release. (#272)
- Groundwork, not yet reachable: the audit database can confirm a pending OAuth connector only with its six-digit pairing code within an hour, only from an allowed platform, by its owner or an admin, with the owner's role for an owner who is no admin; the fifth wrong code revokes the connector. The admin GUI and the MCP server use it in a later release. (#274)
- The page MCP tokens lists each user's own connectors (admins all) with platform, state and role, and every user can disconnect their own connectors. A pending connector is confirmed there with its six-digit pairing code: the caller comes only from the signed-in session, a code that is not six digits is refused before it counts as a wrong one, and attempts and answers are audited (`admin:connector_confirm`, `admin:connector_disconnect`), never the code; a confirmation whose answer cannot be audited is disconnected again. Connectors become pending only with a later release; until then they are confirmed at sign-in. (#277)
- A new connector signed in with Home Assistant starts pending, without a role: `whoami` answers only with a six-digit pairing code, which its user confirms within an hour on the page MCP tokens (otherwise the connector ends). The connector is recorded only with the https or loopback callback of its code exchange; a sign-in without one is refused. The code is derived with the JWT signing key, and only its hash is stored. (#279)
- A connector disconnected on the page Users or MCP tokens is now recorded as revoked by the principal of the admin (`ha:<id>`, `entra:<tid>:<oid>`), no longer by their display name. (#279)
- A caller without a role gets no server instructions at connect time, only how to get access. (#279)
- Connector clients of the Home Assistant sign-in follow stricter rules (with Entra, client ids that are URLs are refused too): a client registers only https or loopback (127.0.0.1, [::1]) callbacks, exact and at most five, and authorizes only with a callback of its own registration; clients without registration and client ids that are URLs (CIMD) are refused. The consent page names the hosts of the callbacks instead of the name the client chose, which is only audited (`connector:register`). (#282)
- In the public mode with Home Assistant sign-in, `/mcp` also accepts personal tokens (`xmt_…`); a bearer of that shape is checked only against the token store, never as a connector token. Client registrations from before the client rules are removed at their first use. (#285)
- News in the admin GUI show headings, lists, bold, code and code blocks, and allowlisted addresses as links (ADR 128). The text is still escaped first; no HTML or image of a news file is ever rendered, and a link always shows its whole address. Italic and `[label](url)` stay as written, and a numbered list always counts from 1. (#292)
- The MCP, ingest and add-on images built from this release ship glibc 2.41-12+deb13u6 (`libc6`, `libc-bin`, and in the add-on `libc-l10n`, `locales`), which fixes CVE-2026-136270; images published earlier keep 2.41-12+deb13u5. (#295)
- The page MCP tokens shows the client address of each personal token's last use, and a use from another address is recorded at once instead of after five minutes (ADR 126). Only the last address is kept, no history; the audit of tool calls has every use. (#296)
- The address is taken from `X-Forwarded-For` only when the request comes from the proxy named in `XOMTRA_TRUSTED_PROXY` (`caddy` in compose), and the MCP server no longer lets uvicorn trust forwarding headers from the loopback. The admin role can issue a token but cannot set its last use. (#296)
- The public MCP server limits requests per client network (ADR 126 E): `/register` 5 an hour, `/token` and `/authorize` with `/consent` 30 a minute each, and 60 refused bearers a minute on `/mcp`; an IPv6 client also counts in its /48 at five times each limit. Over a limit the answer is 429 with `Retry-After`. Caddy caps the request body of `/register`, `/token`, `/revoke`, `/authorize` and `/consent` at 64 KB. The cache of personal tokens is bounded, and a token used from many addresses makes at most 12 database calls a minute. (#299)
- Client registrations of the public MCP server are capped: at most 20 without a sign-in count for one network (IPv4 /24, IPv6 /48), and a further one frees the oldest unused registration of that network; at most 200 in all, where a full store frees the oldest registration without a sign-in. A registration without a sign-in ends after 24 hours, a signed-in one when its refresh token ends. A pending connector that is not confirmed within an hour can no longer be confirmed and is revoked with the MCP server's next sign-in check (at most once a minute), and revoked connectors keep no pairing hash (ADR 126; numbers preliminary). (#301)
- With the Home Assistant sign-in and `XOMTRA_PUBLIC_REACH=direct` written in `.env`, the public mode answers `/mcp` and the OAuth endpoints from anywhere, not only from Claude's IP ranges: any OAuth platform (Grok, ChatGPT, Claude) can add a connector, which gets data only after its owner confirms it with the pairing code in the admin GUI, and personal tokens work from the internet. `CLAUDE_IP_RANGES` is ignored with a warning; with Entra the filter stays until Entra connectors follow the same model (ADR 126 E). (#303)
- With the Home Assistant sign-in a connector may register any `https` or loopback callback (Grok's was refused before): the platform is checked when its owner confirms it, against **Allowed platforms** (ADR 126 E, O14). With Entra ID only Claude's callbacks are accepted, as before; `XOMTRA_ALLOWED_CLIENT_REDIRECT_URIS`, when set, limits both. (#303)
- Without `XOMTRA_PUBLIC_REACH` and `XOMTRA_ACCESS_MODE` the MCP server and the admin GUI now run local (before: public), as Caddy and the secrets already did. Compose and the add-on always set a reach, so installations do not change; a hand-made setup that relied on the old default sets `XOMTRA_PUBLIC_REACH=direct`. (#303)
- The check `ai-review` keeps the model's verdict of the same commit when the maintainer approves, instead of reviewing it again; with `risk-ack` or `review-skip`, or without a finished review of the commit by the model in `ai-review.yml`, it reviews as before. The job token reads the workflow file of that run (`actions: read`). A red verdict stays red after approval: a new commit or `risk-ack` changes it. (#306)

## [0.14.1] - 2026-12-03

### Fixed

- The GitHub release of a stable version is no longer marked as the latest release when it is published; only Promote marks it, after the 24-hour canary and a green staging run (ADR 103). The Staging run now starts by itself after the release workflow. (#246)

### Security

- Admin GUI: signing out no longer signs the browser in again at once through Entra ID (or Home Assistant with trusted networks), also not after a reload or a browser restart. Sign-out ends at a page of its own and is written to the audit; *Sign in again* lets Entra ID ask which account. (#251)

## [0.14.0] - 2026-12-02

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

## [0.13.1] - 2026-11-30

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

## [0.13.0] - 2026-11-30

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

## [0.12.1] - 2026-11-30

### Security

- News channel: new pinned signing keys k1 `FBA6C10B9D1BA21C` and k2 `016B73492BEE2142`. The keys pinned in 0.12.0 were replaced before any news file was signed with them, so 0.12.0 shows no news; upgrade to receive them. (#148)

## [0.12.0] - 2026-11-29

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

## [0.11.0] - 2026-11-28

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

## [0.10.0] - 2026-11-28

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

## [0.9.2] - 2026-11-27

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

## [0.9.1] - 2026-11-27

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

## [0.9.0] - 2026-11-27

### Added

- Admin page **Answers** (ADR 090): named sets of answer guidelines kept in the local
  database. Factory sets **Default** (relevant data first, the answer first, then a chart
  or a table, friendly tone, with topics: energy with solar, battery, feed-in and costs;
  security with alarms, cameras and motion, counted per area and never per person;
  vehicles; heating and indoor climate; water; device health; the weekly overview, each
  with what to look at, which charts and optional external sources such as spot prices,
  weather or fuel prices), **Concise** (as short as possible, no jokes) and **Core
  only** (no guidelines); custom sets (up to 20, 8,000 characters each) are duplicated from any set and edited in
  the browser, with a preview of exactly what the assistant gets, a history with restore,
  and export and import as JSON. One set is active; a change applies within 30 seconds,
  without a restart.

### Changed

- The default answer guidelines aim at relevant results and readable answers: search
  before answering, compare periods, rank findings, answer first, charts or compact
  tables, "what to check" at the end.
- The core rules also cover conclusions about persons, invented values and read only
  access; they come before every set and cannot be changed or turned off.
- Tool descriptions carry only the short core rules; `answer_guidelines` in the results
  of `server_info`, `get_findings` and `get_weekly_summary` carry the core rules and the
  active set; other data results name the active set (`answer_guidelines_set`).

### Removed

- Add-on options `answer_style` and `default_guidelines` and the variables
  `XOMTRA_ANSWER_STYLE` and `XOMTRA_DEFAULT_GUIDELINES`, including the pub style.
  **Upgrade note:** every installation starts with the set Default (also those that had
  the pub style). If you had turned the guidelines off, activate **Core only** on the
  page Answers; a pub-like tone can be written as a custom set (within the core rules).
- The place for a central theme from xomtra.com (ADR 075): no text for the assistant ever
  comes from a central service.

## [0.8.0] - 2026-11-27

### Added

- Admin page **Access** (public access with Home Assistant sign-in, ADR 081): give HA
  users who are not administrators the role `xomtra.Reader`, and see every sign-in of
  the Claude connector with **Disconnect**.
- Claude connector sign-ins end after `XOMTRA_SESSION_DAYS` (default 180); in the last
  14 days `server_info` asks the assistant to tell the user to connect again.
- Guide [which installation to choose](docs/setup/choose-edition.md): limits of the
  add-on and of an own machine, supported AI assistants, what the external connector
  needs (domain, A record, port 443, certificate, sign-in).
- Answer style option (add-on option `answer_style`, `XOMTRA_ANSWER_STYLE`): `friendly`
  (default) or `pub`, the crude style of 0.7.x with personal humour (ADR 080).

### Changed

- Home Assistant sign-in is the default (`XOMTRA_AUTH_MODE=ha`); Entra ID stays an
  option (ADR 081). **Upgrade note:** installations with Entra ID that did not set
  `XOMTRA_AUTH_MODE` must add `XOMTRA_AUTH_MODE=entra` to `.env` (the server refuses to
  start with Entra values and no mode, with this hint).
- Public access with Home Assistant sign-in: only HA administrators get in by default
  (`XOMTRA_HA_ROLE_MAP` default `admin=xomtra.Admin,user=`); other users need a role on
  the page Access. **Upgrade note:** users who were Readers through the old default
  need that role on the page Access.
- Claude connector with Home Assistant sign-in requires two-factor authentication in
  HA (`XOMTRA_HA_REQUIRE_MFA`, default `true`).
- Default answer style is friendly with light humour; the crude pub style is an option.
- Core rules also forbid politically or religiously tinged jokes and innuendo, in every
  style and theme.
- Personal tokens expire after at most a year (30, 90 or 365 days, 90 by default); the
  option "never" is gone. Existing tokens keep their expiry.
- Admin GUI: the note on AI assistants says plainly that claude.ai needs an installation
  on its own virtual machine with a public address and that ChatGPT and other cloud
  assistants are not supported yet.

### Security

- The Claude connector keeps no Home Assistant token of the user: it is revoked right
  after the sign-in (as the admin GUI already did). Requests are checked against the
  session, the access list and, with an administrator token in xomtra's HA connection,
  HA's user directory. Audit records `connector:sign_in` (with `ha_token_revoked`) and
  `connector:session_refused`.

## [0.7.1] - 2026-11-26

### Added

- Option to turn off the default answer style (add-on option `default_guidelines`,
  `XOMTRA_DEFAULT_GUIDELINES=false` elsewhere), with a note on the admin pages for
  tokens and clients (ADR 080).
- Place for a central theme from xomtra.com (ADR 075, e.g. Christmas, Easter,
  Halloween): when one is active it comes first in `answer_guidelines` and takes
  precedence over the default style. It cannot be turned off, is forgotten 24 hours
  after it was received and never overrides the core rules.

### Changed

- Default answer style: very funny, crude and vulgar, like a mate in the pub, fitted to
  the language, country, culture and locality of the installation and to the owner's
  line of work when the user mentions it (never to wealth or status), for the user as
  the occupant of the property; teasing the user only with tact; facts stay exact
  (ADR 073, 080).
- Humour made personal and a bit politically incorrect: the assistant uses what it
  already knows about the user from its own context (memory, profile, conversation),
  never personal details inferred from the house data, never the user's clients or
  employers by name, always within the core rules (ADR 080).
- Core rules that always apply, also with the default style off and above a central
  theme: no jokes, irony or vulgarity about accidents, faults, outages, risky
  situations or threats to life or health; no sexist, racist, homophobic, xenophobic
  or political jokes or innuendo and no slurs against any group.

## [0.7.0] - 2026-11-26

### Added

- Docker Compose installs with one command (ADR 077): `docker compose up -d` works
  without a `.env`. The new one-shot service `secrets-init` generates every internal
  password and key into the Docker volume `secrets` (one file per service, readable
  only by its user) and finds the server's LAN address for the local access mode.
- Setup page in the admin GUI (`/admin/setup`): the Home Assistant URL and token are
  entered in the browser after the first start, checked against Home Assistant and
  stored encrypted in Postgres. Until then a one-time link is printed to
  `docker compose logs admin`; the stream and the hourly ingest wait for the connection.
  Signed-in administrators can change the URL or token later on the same page.
- Guide [docs/setup/docker.md](docs/setup/docker.md).

### Changed

- Tone of answers with xomtra data: humour is now the default style, with at least one
  joke or witty remark in every answer (about the house and the data, never about people,
  safety, health or a fault, and never at the cost of exact facts). Applies to the server
  instructions, `answer_guidelines` and the rules in tool descriptions (ADR 073, 080).
- Compose defaults: `XOMTRA_ACCESS_MODE=local`, `XOMTRA_AUTH_MODE=ha`, `ADMIN_CIDR` all
  private ranges; no variable is required any more. Public access still needs its
  values in `.env`.
- `init-env.sh` is an optional guide and no longer writes internal passwords.
  **Upgrade note:** an existing `.env` with passwords keeps working; on the first start
  `secrets-init` takes them over into the volume `secrets`, after which they can be
  removed from `.env`. Back up the volume `secrets` together with the data volumes.
- The documentation and the Claude Desktop extension now say precisely what "read only"
  means: xomtra only reads and never calls Home Assistant services, and the assistant
  gets read-only tools over xomtra's own data. Home Assistant has no read-only tokens,
  so this is guaranteed by xomtra's code; the Docker guide explains why a separate
  non-admin user is still recommended (access can be revoked at any time).

## [0.6.2] - 2026-11-26

### Fixed

- The default guidelines for answering with xomtra data (findings are hypotheses, no
  conclusions about people unless asked, friendly tone) now also reach clients that do
  not pass the server instructions to the model, such as a proxy between Claude and a
  local MCP server: a short version is part of every data tool description, and the
  full text comes with `server_info`, `get_findings` and `get_weekly_summary`
  (`answer_guidelines`).

## [0.6.1] - 2026-11-26

### Added

- Admin GUI, Tokens and Connect clients: a note on which AI assistants can connect to
  the local access mode (assistants on a computer in the LAN, not cloud connectors
  such as claude.ai or ChatGPT).
- Admin GUI footer with the version (links to its release notes), xomtra.com, the
  documentation and bug reports. The links open in a new tab and send no Referer.

### Changed

- Claude Desktop extension: the xomtra icon and xomtra.com as its homepage.
- Admin GUI overview: smaller card values that fit on one line, clearer catalog column
  names (entity kind, entities, stale entities), the profiling time in the local
  format, and the backup note in one box.

### Fixed

- Claude Desktop extension did not start in Claude Desktop's built-in Node.js
  ("Unable to connect to extension server"): the bridge only started when run as the
  main script. It now always starts.
- Claude Desktop extension: a server it cannot connect to (wrong address, or on macOS
  Claude not allowed in Local Network) now gives an error with a hint within 10 s
  instead of Claude Desktop's "Unable to connect to extension server" after a minute.
- Admin GUI: Safari saved the Claude Desktop extension as `xomtra.zip`. It is now
  sent as `application/octet-stream` with a plain file name and saves as
  `xomtra.mcpb`.
- Admin GUI after an upgrade: the browser kept the previous version's stylesheet and
  script (cached for an hour or a day) and showed the new pages half unstyled. Their
  URLs now carry a version (also the tips and the icon), so an upgrade loads the new
  ones, and the token diagram stays readable without its stylesheet.
- Home Assistant add-on: the update dialog said "No changelog found". The add-on now
  ships its own `CHANGELOG.md` with the last five released versions;
  `scripts/release.py prepare` writes it and `check` refuses a tag without it.

## [0.6.0] - 2026-11-26

### Added

- Admin GUI and add-on options in Czech, German, Polish and Dutch: the GUI follows Home
  Assistant's language (outside Home Assistant the browser's), English stays the
  default. Entity names, values and code stay as they are.
- Analysis settings: "Reset all to defaults" sets every changed setting back to its
  default in one step (confirmed with a tick box, recorded in the history and audit).
- Admin GUI: explanations of the columns and cards on hover or focus, in the language of
  Home Assistant (English, Czech, German, Polish, Dutch); numbers with digit grouping,
  shares as percentages, dates and times in Home Assistant's number, date and time
  format and time zone (outside Home Assistant the browser's).
- Free disk space of the lake on the admin overview. Below
  `XOMTRA_WORKER_STOP_FREE_RATIO` (default 3 %) the worker pauses the stream and the
  writing jobs until there is space again, then catches up from Home Assistant's
  history; the retention still runs (ADR 072).
- Home Assistant add-on: the overview and the documentation say that Home Assistant
  backups do not include the lake (history and findings) and recommend xomtra on its
  own virtual machine for backups of the whole history.
- Default guidance for the LLM in the MCP server's instructions (ADR 073): findings as
  hypotheses with their strength and window, statements based on fetched data, local
  time, no conclusions about a person unless asked, a friendly tone with the odd joke or irony,
  and no advice on locks or alarms from a finding alone. Advisory for the model; the
  server's access rules are unchanged.
- Tokens page: a picture of how a token connects an LLM agent with xomtra and that
  xomtra only reads Home Assistant, with the page's actions on it.

### Changed

- The admin GUI has the look of xomtra.com: the xomtra mark and wordmark, Geist and
  Geist Mono (bundled, no external requests), graphite and indigo colours. It is dark
  by default; behind Home Assistant Ingress it turns light when Home Assistant is in
  light mode. The add-on has an icon and a logo for the add-on store.
- The add-on's website link in Home Assistant points to https://xomtra.com instead of
  the GitHub repository.

### Fixed

- Home Assistant add-on: after a restore from a backup (which leaves the lake out) it
  failed on Parquet files the catalog still named. It now detects the missing lake,
  starts a new one and loads the history from Home Assistant again; tokens, audit and
  analysis settings stay.
- Worker on a new lake (first start, or after a restore without it): the live stream
  and the missed jobs both created the `bronze` schema, one failed on the DuckLake
  transaction conflict and the stream reconnected. The worker now creates the lake's
  schemas and tables once before the stream and the jobs start.
- Admin GUI behind Home Assistant Ingress: forms (issuing a token, settings) were still
  refused with "Cross-site request refused" when Home Assistant is opened over plain
  `http://` in the LAN. Browsers send `Sec-Fetch-Site` only to https origins, and the
  Origin does not match the forwarded host that reaches the add-on. Behind Ingress the
  forms now carry a token bound to the Home Assistant user and the Ingress session;
  `Sec-Fetch-Site: cross-site` or `same-site` is still refused.
- Postgres no longer logs DuckLake's commit retries ("duplicate key value violates
  unique constraint ducklake_snapshot_pkey") as errors: the stream and the jobs write
  at the same time and DuckLake retries such a commit by design. Errors of the catalog
  database are left to the services, which log them.

## [0.5.1] - 2026-11-26

### Fixed

- Home Assistant add-on: it did not start ("expected url" for `mcp_url`). The empty
  default of the optional option failed the Supervisor's check of `url?`; optional
  options now have no default, and a test keeps the defaults in line with the schema.
- `migrate-from-hammond.sh` stopped at its first step: `docker compose -p hammond down`
  read the new `compose.yaml` with the old `.env` and failed on the missing `XOMTRA_*`
  variables. It now stops and removes the old containers and networks by their compose
  labels.
- Postgres (add-on and compose) logs errors without the failed statement. DuckLake
  retries a commit when another writer took its snapshot id, and the statement filled
  the add-on log with Home Assistant data.
- Claude Desktop extension downloaded from the admin GUI: for a plain `http://` address
  (the add-on in the LAN) *Allow unencrypted http://* is checked by default; before, the
  extension refused the add-on's endpoint until the user found the checkbox.
- Admin GUI behind Home Assistant Ingress: every form (issuing a token, settings) was
  refused with 403 when Home Assistant is opened through another address than its own
  host, e.g. behind a reverse proxy. The cross-site check now trusts the browser's
  `Sec-Fetch-Site` header and compares the Origin only where that header is missing.

## [0.5.0] - 2026-11-25

### Added

- Home Assistant add-on (lite edition, in development): one container with Postgres,
  the worker and the MCP server for the LAN, supervised by s6-overlay; internal secrets
  and the Postgres cluster are generated on the first start in `/data`; Home Assistant
  is reached through the Supervisor. Built, scanned and started in CI (job `addon`).
  `XOMTRA_HA_URL=http://supervisor/core` uses the Supervisor's WebSocket endpoint.
- Admin GUI behind Home Assistant Ingress (ADR 070, add-on): `XOMTRA_AUTH_MODE=ingress`
  takes the user from the Supervisor's `X-Remote-User-*` headers, accepts only the
  Ingress proxy's address and serves its links under `X-Ingress-Path`;
  `XOMTRA_DAGSTER_UI=false` hides the Dagster link. The add-on shows the GUI in the
  sidebar for HA administrators.
- Home Assistant add-on repository (`repository.yaml`): the add-on images
  `xomtra-addon-amd64` and `xomtra-addon-aarch64` are built natively, signed and
  published with every commit of `main` and promoted with every release;
  `scripts/release.py` keeps the add-on version in step.
- Admin GUI page *Analysis settings* (ADR 060): thresholds of correlations, anomalies
  and change points can be changed without a restart, with a preview of their effect on
  the current findings and a history of changes. A stored value wins over the ingest's
  environment variable. New schema `analysis` in the audit database (created by
  `ensure-databases`), new ingest variable `XOMTRA_ANALYSIS_SETTINGS_DB` (default
  `audit`).
- Admin GUI page *Findings* (ADR 060 point 6): a finding can be dismissed (the pair of
  entities of a correlation, the entity of an anomaly or change point), for good or
  until a date, and undone. The ingest flags matching findings `dismissed` after every
  run; `get_findings` and the weekly summary hide them like the other flags.
- Low-power indicator (ADR 067): every correlation run records its confidence in
  `catalog.analysis_run`: `low` with fewer than 30 analysed series or less than 80 % of
  the analysed entities in an HA area. `get_findings` returns it per window
  (`confidence`, no entity names); the admin page *Findings* shows it with the analysed
  entities that have no area. The thresholds are not tightened: on the synthetic
  households a stricter q or |r| did not lower the false discovery rate, complete areas
  did.
- Usefulness of findings (ADR 062 point 9, ADR 068): every finding gets `strength`,
  `evidence`, `nontriviality`, `action_category` and `usefulness` = R0 =
  √(strength · evidence); findings are ranked by it within type and window. Trivial
  relations (T1–T6: one device, one quantity twice, a helper and its source, one device
  class twice in one area, known physics, a collection artefact) get the flag `trivial`
  and are hidden by default. Categories come from the public, versioned rulebook
  `hacore/rules/actionability.toml` (17 entity families). `get_findings` returns
  `usefulness`, `action_category` and `trivial_rule`, and `ranking_version` in
  `methods`; the admin page *Findings* shows them.
- Analysis setting *Indirect and common-factor relations* (ADR 062 point 10,
  `XOMTRA_CORRELATION_STRUCTURE_DISPLAY`): `hide` (default), `lower` or `show`. New
  column `hidden` in `catalog.finding` decides what `get_findings`, the weekly summary
  and the admin hide by default (older rows: any flag). The weekly summary orders by
  usefulness.
- Preregistration of the usefulness evaluation (`docs/evaluation/usefulness-prereg.md`)
  and its metrics in `hacore.public.ratings`: Krippendorff's α (ordinal), weighted κ,
  NDCG@10, precision@10, cluster bootstrap over households and the simulation that
  fixes the human sample at 200 findings. `hacore.public.usefulness_sample` draws the
  stratified sample of findings on public data (manual job `usefulness-sample` of the
  validation workflow, CSV artifact kept 30 days, CC BY citation).
- Rulebook 1.0.1: a gas or smoke detector (`binary_sensor`) is air quality, a gas meter
  energy (both were air quality).
- Validation on public data (ADR 065, Gate 1c point 6): `hacore.public` fetches the IDEAL
  hourly readings with HTTP range requests (member list pinned, CRC-32 checked) and
  measures the cross-household null of correlations and anomalies
  (`python -m hacore.public.crosshouse`); `hacore.synthetic.benchmark` measures run time
  and memory. The nightly workflow `validation.yml` runs both on amd64 and arm64 and
  prints only aggregate metrics.

### Changed

- **Breaking: hammond is now xomtra (ADR 071).** The project moved to the organization
  **xomtra** (repository `github.com/xomtra/xomtra`) and every name follows: images
  `ghcr.io/xomtra/xomtra-{mcp,ingest,caddy}` and `xomtra-addon-{amd64,aarch64}`, Python
  packages `xomtra_mcp` and `xomtra_ingest`, commands `xomtra-*`, environment variables
  `XOMTRA_*`, compose project `xomtra` (containers and volumes), lake bucket `xomtra`,
  Postgres roles `xomtra_ops`, `xomtra_audit` and `xomtra_audit_admin`, Entra roles
  `xomtra.Admin` and `xomtra.Reader`, Home Assistant labels `xomtra_no_ingest` and
  `xomtra_no_analysis`, personal tokens `xmt_…` and the add-on slug `xomtra`. Releases up
  to 0.4.1 keep the image addresses of their `images.env`; signatures of new releases
  name the new repository. Upgrade: put the `*_IMAGE` lines of the release's
  `images.env` into `.env` (still under the old names) and run
  `deploy/compose/migrate-from-hammond.sh`: it rewrites `.env`, copies the volumes,
  renames the Postgres roles, copies the bucket and updates the DuckLake catalog,
  keeping the old data until you remove it. Then add the Entra roles, rename the labels
  in Home Assistant and issue new personal tokens (the old `hmd_…` tokens stop working).
- Anomalies v2 (ADR 066): the scale of a series is at least a quarter of its 99th
  percentile deviation in the baseline. Heavy-tailed series (appliances idling most
  hours) were scaled by their idle noise, so their ordinary use saturated the z cap and
  real episodes could not stand out (recall of planted episodes on the IDEAL homes was
  about 0). Normal series are not affected.

### Fixed

- `compose.lite.yaml` defaulted to the ingest image 0.3.0, which has no `worker`;
  `scripts/release.py` now keeps it at the release version like `compose.yaml`.

## [0.4.1] - 2026-11-25

### Fixed

- Anomalies v2 found nothing on a real installation: a few nearly constant sensors had
  a robust scale near 0 and z in the millions, which made the pooled reference so heavy
  that no episode passed. The scale is now at least the sensor's resolution and the
  episode statistic caps `|z|` at 50 (`HAMMOND_ANOMALY_Z_CAP`).
- Correlations: the stored top 100 of a window held only duplicates and same-device
  pairs after the unflagged ones, so explained relations (`indirect`, `house_context`,
  ...) were never stored. Explained and unstable pairs now come before the trivial
  ones.

## [0.4.0] - 2026-11-25

### Added

- Editions (ADR 050): `HAMMOND_EDITION=full|lite` selects default retention and DuckDB
  memory; `HAMMOND_LAKE_DATA_PATH` keeps the lake data files in a local directory
  instead of object storage (no SeaweedFS needed). Existing installations are unchanged.
- `hammond-ingest worker` (ADR 050): live stream and the scheduled jobs in one process
  instead of Dagster, with runs in the new Postgres database `ops`; `hammond-ingest job`
  and `hammond-ingest runs`. `deploy/compose/compose.lite.yaml` runs the lite edition
  (no SeaweedFS, no Dagster, lake data in a local volume).
- Synthetic households with known truth for evaluating the analyses
  (`hacore.synthetic`, `python -m hacore.synthetic.evaluate`, ADR 062): archetypes,
  hidden drivers, planted relations, defects and inserted events. See
  docs/analysis-evaluation.md.
- Correlation findings carry `p_value` and `explained_by`, and new flags
  `common_factor`, `indirect` and `unstable` (ADR 062). `get_findings` returns them;
  flagged findings are hidden unless `include_flagged`.
- Correlation flag `same_area` (ADR 064): a relation between two entities in one Home
  Assistant area (or, without an area, one area named in their ids or names) is
  explained by the room's occupancy and ranked after the unflagged findings.
- Correlation flag `house_context` (ADR 064): a relation explained by a presence
  entity of the residents. Groups and drivers reach the analyses through a
  domain-neutral context (`hacore.context`); Home Assistant is its first adapter.

### Changed

- Correlation significance v2 (ADR 062, `HAMMOND_CORRELATION_METHOD=v2`, default):
  variance of `r` from the autocorrelations of both series, an empirical null of
  circularly shifted pairs instead of Bonferroni over lags, and structural flags. On
  the synthetic households the share of false or unexplained findings drops several
  times; findings between autocorrelated but unrelated series disappear. Set
  `HAMMOND_CORRELATION_METHOD=v1` for the previous method. The next run replaces the
  findings of each window.
- Anomalies and change points v2 (ADR 062, `HAMMOND_ANOMALY_METHOD=v2`, default):
  conformal p-values of anomaly episodes against the installation's own baseline weeks
  and permutation p-values of change points (AR(1) surrogates), each with the
  Benjamini–Hochberg FDR over all series (`HAMMOND_ANOMALY_MAX_Q`, 0.05) instead of
  fixed thresholds per series. With many series far fewer false anomalies; in a very
  small installation only strong ones pass. Findings carry `p_value` and `q_value`.
  Set `HAMMOND_ANOMALY_METHOD=v1` for the previous method.

## [0.3.0] - 2026-11-24

### Added

- The label ids that leave entities out are settings: `HAMMOND_LABEL_NO_INGEST` and
  `HAMMOND_LABEL_NO_ANALYSIS` (defaults `hammond_no_ingest`, `hammond_no_analysis`).
- Sign-in with a Home Assistant account (`HAMMOND_AUTH_MODE=ha`, ADR 053) for the
  Claude connector and the admin GUI: HA administrators get `HAmmond.Admin`, other users
  `HAmmond.Reader` (`HAMMOND_HA_ROLE_MAP`, optional `HAMMOND_HA_ALLOWED_USERS`,
  `HAMMOND_HA_AUTH_URL`). See docs/setup/ha-login.md.
- Local access mode (`HAMMOND_ACCESS_MODE=local`, ADR 056/059): MCP and admin GUI only in
  the LAN behind Caddy's local CA (`HAMMOND_LOCAL_HOST`, `LAN_CIDR`), personal tokens
  issued and revoked on the new admin page **Tokens**, connect instructions for Claude
  Desktop, Claude Code and other MCP clients. See docs/setup/local-access.md.
- Claude Desktop extension `hammond.mcpb` (dependency-free stdio bridge): downloadable
  from the admin GUI with the server address filled in, and attached to releases.
- `deploy/compose/init-env.sh` creates `.env` with every internal password and key
  generated (ADR 061); `--fill` completes an existing `.env` after an update.
- Audit records carry the identity provider (`idp`: `entra`, `ha`, `token`); `whoami`
  shows it, `server_info` shows the access mode.

### Changed

- The Caddy image starts through `hammond-caddy`, which picks the configuration of
  `HAMMOND_ACCESS_MODE` and checks the values it needs. In compose, `ACME_EMAIL`,
  `CLOUDFLARE_API_TOKEN`, `CLAUDE_IP_RANGES` and `HAMMOND_PUBLIC_HOST` are no longer
  required by compose itself; Caddy refuses to start without them in the public mode.
  Upgrade: nothing to do, existing `.env` files keep the public mode.
- `postgres-init` adds the column `audit.tool_call.idp` and the schema `access` (personal
  tokens) to existing installations.

Upgrade from 0.2.0: take `compose.yaml`, `postgres/ensure-databases.sh` and the new
`init-env.sh` from the tag and the image lines from `hammond-0.3.0-images.env`.
Optionally run `./init-env.sh --fill` to add the new keys with their defaults (it never
changes existing values). An `.env` without the new keys keeps working: public access
with Entra ID as before.

## [0.2.0] - 2026-11-24

### Added

- Anomalies (unusual hours against the same hour of the week) and change points
  (lasting level shifts of daily means) of single entities in `catalog.finding`, run
  daily after the correlations (`HAMMOND_ANOMALIES_ENABLED`, `HAMMOND_ANOMALY_*`,
  `HAMMOND_CHANGEPOINT_*`).
- MCP tools `get_findings` (findings with entity names, trivial ones hidden by default)
  and `get_weekly_summary` (anomalies and change points of a week, correlations new or
  gone), both also for `HAmmond.Reader`.
- Dagster job `findings_weekly` (Monday 07:00) keeping weekly snapshots of the findings
  in `catalog.finding_weekly` (view `catalog_finding_weekly`, 104 weeks).

### Fixed

- Caddy answers refused requests with a short `text/plain` body (404 for unknown paths
  such as `/`, 403 for Claude-only endpoints and `/admin` from elsewhere); the empty
  response without a Content-Type made Safari offer it as a file download.

### Security

- Entities hidden from a role are also removed from the group lists (`entity_group`,
  `related_group`) of the findings it can see; before, a hidden entity could appear
  there as a near-duplicate of a visible one.

## [0.1.0] - 2026-11-23

### Added

- MCP server (FastMCP) for Claude with sign-in through Microsoft Entra ID (OAuth proxy),
  roles `HAmmond.Admin` and `HAmmond.Reader` from Entra app roles (#2).
- Public entry through Caddy: TLS via ACME DNS-01, OAuth endpoints open, MCP and token
  endpoints only from Claude's IP ranges (#4, #5).
- Data ingest from Home Assistant: live state stream, history and statistics backfill,
  bronze and silver layers in DuckLake on SeaweedFS (S3) and Postgres, Dagster jobs,
  retention (#6, #11, #12, #13).
- Entity catalog with drift detection and MCP data tools `search_catalog`,
  `describe_entity`, `list_views`, `get_timeseries`, `query_sql`; policy per role,
  SQL guard, read-only DuckDB lockdown and an audit log in Postgres (#14).
- Admin GUI with Entra sign-in and the Dagster UI behind it, reachable only from the
  admin network (#15).
- Correlations between entities (`catalog.finding`, MCP view `catalog_finding`),
  optional outside temperature from the Open-Meteo archive (#16, #18–#21).
- Home Assistant labels `hammond_no_ingest` and `hammond_no_analysis` exclude entities
  or devices from ingest and analysis (#21).
- Release management: SemVer tags, release workflow that promotes the tested images,
  signs them and publishes a GitHub release with pinned digests (#22).

### Changed

- Role `HAmmond.Reader` no longer sees state attributes; audit records are kept for
  90 days (`AUDIT_RETENTION_DAYS`) (#17).

[Unreleased]: https://github.com/xomtra/xomtra/compare/v0.19.1...HEAD
[0.19.1]: https://github.com/xomtra/xomtra/compare/v0.19.0...v0.19.1
[0.19.0]: https://github.com/xomtra/xomtra/compare/v0.18.1...v0.19.0
[0.18.1]: https://github.com/xomtra/xomtra/compare/v0.18.0...v0.18.1
[0.18.0]: https://github.com/xomtra/xomtra/compare/v0.17.0...v0.18.0
[0.17.0]: https://github.com/xomtra/xomtra/compare/v0.16.0...v0.17.0
[0.16.0]: https://github.com/xomtra/xomtra/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/xomtra/xomtra/compare/v0.14.1...v0.15.0
[0.14.1]: https://github.com/xomtra/xomtra/compare/v0.14.0...v0.14.1
[0.14.0]: https://github.com/xomtra/xomtra/compare/v0.13.1...v0.14.0
[0.13.1]: https://github.com/xomtra/xomtra/compare/v0.13.0...v0.13.1
[0.13.0]: https://github.com/xomtra/xomtra/compare/v0.12.1...v0.13.0
[0.12.1]: https://github.com/xomtra/xomtra/compare/v0.12.0...v0.12.1
[0.12.0]: https://github.com/xomtra/xomtra/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/xomtra/xomtra/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/xomtra/xomtra/compare/v0.9.2...v0.10.0
[0.9.2]: https://github.com/xomtra/xomtra/compare/v0.9.1...v0.9.2
[0.9.1]: https://github.com/xomtra/xomtra/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/xomtra/xomtra/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/xomtra/xomtra/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/xomtra/xomtra/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/xomtra/xomtra/compare/v0.6.2...v0.7.0
[0.6.2]: https://github.com/xomtra/xomtra/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/xomtra/xomtra/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/xomtra/xomtra/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/xomtra/xomtra/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/xomtra/xomtra/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/xomtra/xomtra/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/xomtra/xomtra/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/xomtra/xomtra/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/xomtra/xomtra/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/xomtra/xomtra/releases/tag/v0.1.0
