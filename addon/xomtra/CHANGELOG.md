# Changelog

## 0.19.0 - 2026-12-28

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

## 0.18.1 - 2026-12-24

### Security

- `query_sql` refuses more functions of the engine: those that plan SQL given as text (`json_serialize_plan`), those that read the engine's catalog (`pg_get_viewdef`, `pg_get_constraintdef`, `format_type`, `get_block_size`) and those that expose the statistics of a whole table (`stats`, `bitstring_agg`). In all earlier versions a signed-in caller whose role has the tool `query_sql` could use them to learn about data the role hides: the names and types of hidden columns, the smallest and largest value of a column (texts shortened) and the patterns of hidden entities, and with `bitstring_agg` the range of a hidden column from the length of the result. Whole rows, writing, files and the network stayed refused. The guard also folds only ASCII letters of a name, as the engine does. An independent test runs the accepted functions with arguments of many types (sampled for most, and bounded for the slow functions and the collations, which have their own tests) in two installations that differ only in the hidden data and checks that none answers differently; it also shows that the engine does not resolve a name spelled with a non-ASCII letter to a refused function. (#422)

## 0.18.0 - 2026-12-23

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

## 0.17.0 - 2026-12-23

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

## 0.16.0 - 2026-12-13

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

Older versions: https://github.com/xomtra/xomtra/blob/main/CHANGELOG.md
