# Admin GUI and Dagster UI

`https://<public-host>/admin/` (or `https://<local-host>/admin/` in [local access](local-access.md))
shows the state of the installation. Sign-in with a
[Home Assistant administrator account](ha-login.md) (default) or, with
`XOMTRA_AUTH_MODE=entra`, with Entra ID.

Every page and action names the roles that may use it, checked on the server for every
request; anything not named is for `xomtra.Admin` only. Users with any other role
(`xomtra.Reader`) see one item, **My assistants**: the same page with their own connectors and tokens
(issue, list, revoke), and the page of a new token shows how to connect the client; every other page is
refused and the refusal is in the audit log.

The menu of an admin has eight items (the Dagster UI of the standard edition, last row, is opened by its address, not from the menu); pages of one item are tabs under its heading.
Old addresses (`/findings`, `/access`, `/reader`) redirect to the new pages after the
role check, so other roles get a refusal, not the redirect.

| Item | Tabs and content |
| --- | --- |
| Overview `/` | cards (Home Assistant, free disk, Data Lake size, last state and statistic, **News** with **Check now**, see [news.md](news.md)), warnings (instance conflict, full disk, unreachable Home Assistant, far fewer findings than usual: an administrator can confirm that the new number is right, once for a run and with a reason, and the next analysis takes it as the usual one, ADR 165), the current findings (those kept after an unexpected zero show when they were *last found*) with *Dismiss* (for good or for 30/90/365 days, with a reason), the box *Analysis limits* and the memory warning (below), the confidence of the last correlation runs (low power, area coverage, presence, ADR 067), the dismissed findings with *Undo*, and **Download diagnostics** (`/diagnostics`, ADR 114: a JSON file for a support request; see below) |
| Home Assistant | **Connection** `/ha`: state, address and entities of the connection and where it is set (the Supervisor in the add-on, `.env`, or *Change the Home Assistant URL or token*, which opens `/setup`); **Instance** `/instance`: the Home Assistant instance the data belong to (name, data ID, bound since, last check), a conflict when another instance answers, the history of instances and resets (ADR 096) |
| Users `/users` | Docker with Home Assistant or Entra sign-in only: users and their role in xomtra (ADR 097 B): Home Assistant users the role `xomtra.Reader` (HA administrators are always `xomtra.Admin`), Entra users `xomtra.Reader` or `xomtra.Admin`, each with **Disconnect everywhere** |
| MCP roles `/roles` | the built-in roles and what they see; tab **xomtra.Reader** (`/roles/xomtra.Reader`): hidden domains, location patterns, exceptions for single entities, state attributes, views and rows per call, with the history of changes |
| AI assistants `/tokens` | one page without tabs (ADR 132): on top, a connector waiting for its pairing code, with **Confirm** (admins also choose its role) and **Not mine**, audited as `admin:connector_confirm`; in the public mode with Home Assistant sign-in the choice *from the internet* (OAuth connector of Claude, Grok or ChatGPT: picture, five steps and the URL) or *from your LAN* (personal token: picture, five steps and the form); in the local mode only the token part; below, the connected assistants (admins all, everyone else their own, each with **Disconnect**) and the personal tokens (admins all, limited to `xomtra.Reader` by default). The guide for clients `/connect` with the Claude Desktop extension ([local access](local-access.md)) and the allowed platforms are linked from the page |
| Allowed platforms `/platforms` (linked from AI assistants) | the hosts whose OAuth connectors may be confirmed (ADR 126): prefilled `claude.ai`, `claude.com`, `grok.com`, `chatgpt.com`, `deepseek.com`; local apps (`127.0.0.1`, `[::1]`) off; exact host names only; adding, switching and removing are audited (`admin:platform`), removing stops new confirmations but disconnects nobody |
| MCP Guardrails `/answers` | the answer guidelines sets, all editable, nothing fixed in the code (ADR 090, 131; texts in [answer-profiles.md](../answer-profiles.md)); not a security boundary, the MCP roles are |
| Data | **Catalog** `/catalog`: entities per kind and the searchable entity profile (kind, change rate, value range, stale, range shift); **Entity changes** `/drift`: counts of the last 7 days and the changes of the last 30 days; **Retention** `/retention`: retention periods with their cut-off dates and history, the size of every lake table; **Analysis parameters** `/analysis`: the operational settings of the analysis (window, anomalies on or off, findings kept, display of structural relations, time zone) and the history of changes |
| Audit log `/audit` | last 200 calls of MCP tools and of this GUI, with the identity provider (`entra`, `ha`, `token`) |
| Dagster | the Dagster UI (`/admin/dagster/`, standard edition): runs, schedules, launching jobs |

### Diagnostics (ADR 114)

**Download diagnostics** at the end of the overview saves
`xomtra-diagnostics-<version>-<date>.json` for a support request: the versions and the
edition, memory, CPUs and free disk, the access and sign-in modes, the time zone and
its source, the analysis parameters and retention changed here, whether Home Assistant is reachable
(only the kind of its address, such as `private` or `local-name`, its version and the
number of areas, devices and entities), the size and freshness of the Data Lake and the
number of active tokens per role. It holds no tokens, passwords or keys, no address
(only its kind), no users, no entity IDs or names (only counts), no values and no
findings; the list of fields is fixed in the code and checked by a
test. xomtra sends it nowhere: you attach it to a GitHub issue or send it to
support@xomtra.com yourself, after reading it. Only `xomtra.Admin` can download it, and
each download is in the audit log. When the GUI does not open:
`docker compose exec admin xomtra-admin diagnostics > xomtra-diagnostics.json`.

The bundle does not contain logs: the admin GUI cannot read the logs of the other
services (that would need the Docker socket or a Supervisor token, ADR 107).

### Home Assistant instance of the data (ADR 096)

The lake keys states and statistics by `entity_id` and time only, so the data of two
Home Assistant instances would mix. xomtra therefore binds its data to one instance
and checks every new connection against it: the page **Connect Home Assistant** before
it stores a new URL or token, the ingest (live stream, hourly and daily jobs) after
every connect to Home Assistant.

Home Assistant gives API clients no instance id. xomtra gives the data an id of its own
(*data ID*, a UUID) and recognises the instance by a fingerprint: salted digests of the
random ids of its device and entity registry entries, which another instance never
has and the same instance keeps across restarts, upgrades and backup restores. Only
the digests are stored. An installation from before this check takes the fingerprint
from the registries already in its lake on the first connection.

When another instance answers:

- **New URL or token** (Docker edition): the admin GUI asks whether to drop the stored
  data and start over with the new instance. **No** stores nothing and nothing changes.
- **Connection in the environment** (`XOMTRA_HA_URL`, the add-on restored into another
  Home Assistant) or an address that now reaches another instance: the ingest writes
  nothing new and the *Overview* and **Home Assistant › Instance** show the conflict. Fix the
  connection, or choose *Start over with the new instance*.

Starting over asks, in this order: whether to back up the data first (an export to a
directory comes with ADR 093; until then the page points to the
[backup guide](backup.md), in the add-on to a backup in Home Assistant, which does not
include the Data Lake), then the word shown on the page (*DELETE*, cs *SMAZAT*, de
*LÖSCHEN*, pl *USUŃ*, nl *VERWIJDEREN*). Then xomtra stops all writes, waits about 45
seconds for the stream to notice, drops every table and file of the Data Lake (its
catalog in Postgres and its files in S3 or on disk), stores the new connection and
binds the new instance. Dismissed findings and Claude connector sign-ins with Home
Assistant accounts end; personal MCP tokens, analysis parameters, retention, answer
sets and the audit log stay. Every step is in the audit log (`admin:instance_reset`).
Sign-ins to the admin GUI from before the reset end, so sign in with the new Home
Assistant. The new instance's history then loads as on a new installation.

### Retention (ADR 094)

The three retention periods (states, 5-minute statistics, hourly statistics; 1 to 3650
days) are set on the page **Retention**. A value saved there wins over the
installation's configuration (`XOMTRA_*_RETENTION_DAYS` in compose, the add-on's options
`*_retention_days`), which stays the default; *Reset* hands the period back to it. The
next retention run (daily at 03:30, or earlier when the disk runs full) uses the value,
without a restart. A shorter period than the current one asks for a confirmation,
because the next run deletes the older data for good (xomtra can load again only what
Home Assistant still keeps). Changes are stored like the analysis settings (schema
`analysis` of the audit database, with who, when, value and reason) and every change is
in the audit (`admin:retention_setting`, with the previous value).

### Analysis parameters (ADR 060, ADR 113)

The page sets only operational parameters: the analysis window (`auto` or a fixed number
of days), anomalies and change points on or off, how many findings are kept, how
structural relations are shown, and the time zone. A value saved on this page wins over
the ingest's environment variable (`XOMTRA_ANALYSIS_WINDOW`, …), which wins over the
default. The next analysis run
(daily) uses it; nothing restarts. *Reset* hands the setting back to the environment or
the default. Changes are kept as a history (who, when, value, reason) in the schema
`analysis` of the audit database and every change is in the audit. The GUI's role may
only read and append there; the ingest's role may only call
`analysis.current_settings()`. If the ingest cannot reach the database, it runs with the
environment and logs a warning.

The statistical parameters of the methods (target false discovery rates, z thresholds,
minimum |r|, coverage, lags, windows of the baseline and of the change points, the
method) are not set here (ADR 113): the core is fixed (ADR 090) and calibrated for the
rate of false findings of Gate β, and results of installations stay comparable. Values
stored for them by an earlier version stay in the history, marked as no longer applied,
and the analysis ignores them; the environment variables still set them for
development and evaluation.

### Analysis limits (ADR 078)

The *Overview* says what the analysis leaves out, so a missing finding is not read as
"nothing there":

- Under the findings: anomalies are reported for the last 7 days only and only when
  they stand out at a controlled rate of false findings; a missing anomaly does not mean
  that nothing happened. Beside it: in winter and when the heating season starts or
  ends, more of the reported anomalies are false, because the usual week of a series
  is not yet adjusted for the outside temperature (planned for 1.0, ADR 079; measured
  per season in docs/analysis-evaluation.md).
- The box **Analysis limits**, when the long correlation window of the last run is
  shorter than 365 days or the memory budget left series out: the windows of the
  correlations and the anomalies, the days of history in the lake, why the window is
  shorter (the budget for the number of series, a fixed window, nights that ran out of
  memory), how many series were analysed when the budget left some out, that the whole
  history stays available over MCP, and how to make the window longer.
- A red warning, on the *Overview* and on *Analysis parameters*, while the memory
  budget or a fixed window exceeds the safe limit (25 % of the host's RAM): the estimate
  of the last run's series from the measured table and the RAM. Set the budget or the
  window back to auto.
- With the low-power indicator: a note when no presence entity was analysed.

## Access (ADR 041)

Two independent checks:

1. **Network:** Caddy accepts `/admin` only from `ADMIN_CIDR` (the network of your admin
   machine); from anywhere else it answers `403`.
2. **Identity:** the GUI signs you in with Home Assistant or Entra ID (OpenID Connect,
   code flow with PKCE); the role is xomtra's own (page Users). The session is a row
   in the database (`access.session`, ADR 098): the cookie (signed, `Secure`,
   `HttpOnly`, limited to `/admin`) carries only its id, the session ends after 8 hours,
   at sign-out or with **Disconnect everywhere**, and every request reads the user's
   current role. Caddy asks the GUI (`forward_auth`) before every request to the Dagster
   UI, which is for admins only.

Every page view, sign-in and refused sign-in lands in the audit table
(`tool = 'admin:<page>'`).

## Setup

1. **Entra:** app registration → **Authentication → Add a platform → Web**, redirect URI
   `https://<host>/admin/auth/callback` (with access from the internet next to the
   existing `https://<public-host>/auth/callback`). The first admin signs in through the
   one-time link of `xomtra-admin setup-link` (step 6 of
   [the Entra guide](entra-app-registration.md); an installation that already runs:
   [switch to Entra ID](switch-sign-in.md)).
2. **`.env`:**

   ```dotenv
   ADMIN_CIDR=<admin-cidr>
   XOMTRA_ADMIN_SESSION_KEY=<openssl rand -hex 32>
   AUDIT_ADMIN_PG_PASSWORD=<openssl rand -hex 32>
   ```

3. **Reaching the VM from the admin network:** the public name resolves to the public
   IP. Most routers rewrite the source address of such "hairpin" connections, so Caddy
   would not see your admin address. Add a local DNS record on your router
   `<public-host> → <vm-dmz-ip>` (same certificate, direct path) and a firewall rule
   `<admin-cidr> → <vm-dmz-ip>` TCP 443.
4. `sudo docker compose pull && sudo docker compose up -d`, then open
   `https://<public-host>/admin/` from the admin machine.

The Dagster UI has no port of its own on the host. How to reach Dagster when Caddy does
not run: [Data ingest](ingest.md#4-dagster-ui).
