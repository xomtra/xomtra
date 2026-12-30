# Security principles

How xomtra protects a Home Assistant installation and its history, as the code does it
today (release 0.11.0). Proposals that are not decided yet are listed at the end.
To report a vulnerability, see [SECURITY.md](../SECURITY.md).

## 1. Read only towards Home Assistant

- xomtra reads states, history, registries and statistics over the Home Assistant
  WebSocket API (`packages/hacore`). The client `HAClient` sends only the commands of a
  fixed **allowlist** (`hacore.client.READ_COMMANDS`, ADR 107) and refuses any other
  before sending it: `get_states`, `get_config`,
  `config/{area,floor,label,device,entity}_registry/list`, `history/history_during_period`, `recorder/list_statistic_ids`,
  `recorder/statistics_during_period`, `subscribe_events` only for `state_changed`,
  `unsubscribe_events`, `ping`, and at sign-in `auth/current_user` and
  `config/auth/list` (optional user directory). The single command that changes
  something, `auth/delete_refresh_token`, is not on the list: only the method
  `HAClient.delete_refresh_token` sends it, with nothing but the id, and only the sign-in
  calls it, to delete the Home Assistant session issued for the person signing in, so
  that xomtra keeps none (ADR 084). `call_service`, scripts,
  events and every `config/*/create|update|delete` are refused by xomtra itself
  (`test_ha_allowlist.py`, which also checks that every command in the code is on the
  list). Extending the list is a pull request labelled `security`.
- The allowlist covers the WebSocket API. Over HTTP xomtra talks to Home Assistant only
  for the sign-in with a Home Assistant account (OAuth): it sends the browser to
  `/auth/authorize`, exchanges the code at `/auth/token` and revokes the refresh token
  it got at `/auth/revoke` (ADR 084); the negative tests check that the runtime code
  names none of the known REST endpoints of Home Assistant that change something (a
  list, not a proof). A refused WebSocket command is logged as a warning with its name;
  it is a bug of xomtra, not an action of a user, so it is not an audit record.
- Test helpers that create users and tokens in a throwaway Home Assistant
  (`testing/xomtra_testing`) are not part of the images; an import-linter contract keeps
  the runtime code from importing them.
- Home Assistant has no read-only tokens: a token carries all rights of its user. The
  guarantee is xomtra's code, not a permission in Home Assistant. Hence:
  - with Docker or the VM, give xomtra a **separate Home Assistant user without admin
    rights** ([docker.md](setup/docker.md)); the contract tests check that such a token
    cannot change the configuration of Home Assistant
    (`test_admin_only_commands_are_refused`), and xomtra's own allowlist prevents
    service calls. xomtra **refuses the token of an administrator or owner**: every
    connection with the data token, of the ingest and of the admin GUI, first asks
    `auth/current_user` who it belongs to and reads nothing else until the answer is a
    user without administrator rights. An hour later the connection asks again before
    its next command, also in the middle of a catch-up or a long backfill, and is closed
    if the account was promoted meanwhile (`hacore/data_account.py`, ADR 126 D).
    A check without a clear answer refuses the connection too and is retried. A refused
    token is not saved (audited as `admin:setup`, denied; at a reset of the instance as
    `admin:instance_reset`); a token stored before, or set
    in `.env`, stays unused, and the admin GUI, the diagnostics and the logs say why.
    Every place that connects without this check is pinned by
    `test_unchecked_connections_are_pinned`. The token still carries the rights of its
    user: one that leaked could control devices outside xomtra. HA's user list
    (`config/auth/list`, an administrator's right) comes from the sign-ins of HA
    administrators to the admin GUI, with their own token right before it is revoked.
    The refresh, a failed refresh and a token that could not be revoked are audited.
  - the add-on uses the token the Supervisor gives it (`homeassistant_api: true`), which
    is not checked this way (the exception needs the add-on's edition and the address of
    the Supervisor); that token could do more; the allowlist in `HAClient` limits what xomtra sends with it.
- The AI client never talks to Home Assistant. It gets MCP tools that read xomtra's own
  copy of the data (the lake); there is no tool that writes or controls anything.
- The **MCP server holds no Home Assistant token** (ADR 098). It is the service that
  faces the AI clients, and in the public mode the internet; whoever took it over would
  otherwise get a token that can control the house. Only the ingest and the admin GUI
  read Home Assistant: the MCP server gets neither `XOMTRA_HA_TOKEN` nor
  `XOMTRA_SETTINGS_KEY` (which decrypts the stored token), and its database role may
  read only the address and version of the connection (`setup.ha_status()`).
  `ha_overview` counts the registries stored in the lake. In the add-on all services
  share one container, but only the worker and the admin GUI get the Supervisor's
  token; the MCP server runs as its own user without it (section 9), and the MCP port
  is for the LAN only.
- The data are bound to **one Home Assistant instance** (ADR 096): a fingerprint of
  salted hashes of random device and entity ids from the registries (Home Assistant
  does not give its instance UUID over the API). The setup page checks a new URL or
  token before storing it, the ingest after every connect; when another instance
  answers, nothing of it is written until an admin decides on the page *Home Assistant › Instance*:
  keep the data (the new connection is refused), or drop them and start over after a
  typed confirmation.
- Labels in Home Assistant keep entities out of storage (`xomtra_no_ingest`) or out of the
  analysis (`xomtra_no_analysis`), ADR 044. The live stream stores nothing until it has
  read the labels after a connect, and an answer without them ends the connection.

## 2. Who may call MCP

Every MCP request carries a bearer token; there is no anonymous access except
`XOMTRA_AUTH_MODE=none`, which the configuration refuses outside a loopback address.

| Mode | Where | How the caller is verified |
|---|---|---|
| Local (`XOMTRA_ACCESS_MODE=local`) | add-on, Docker | personal token from the admin GUI |
| Public with Entra ID (`XOMTRA_AUTH_MODE=entra`) | Docker or VM behind Caddy (`XOMTRA_ACCESS_MODE=public`) | OAuth 2.1 via FastMCP's OAuth proxy, one fixed tenant (multi-tenant sign-in is refused) |
| Public with Home Assistant (`XOMTRA_AUTH_MODE=ha`) | Docker or VM behind Caddy (`XOMTRA_ACCESS_MODE=public`) | OAuth proxy with Home Assistant as the identity provider (ADR 053) |

**Personal tokens** (`xomtra_mcp/tokens.py`, ADR 059): `xmt_<id>_<secret>` with a
256-bit secret, shown once. Only the SHA-256 hash is stored, in the schema `access` of the
Postgres database. The MCP server's database role may only call
`access.verify_token(hash)` (SECURITY DEFINER); the admin role may issue and revoke, never
delete. Like a long-lived token in Home Assistant, a token belongs to the user who issued
it and has that user's role (ADR 097 B), read by `verify_token` at every verification;
its stored role is only a cap (an admin may issue a token limited to `xomtra.Reader`).
When the user loses the role or access, the token loses it too. Tokens issued before
this change have no user and keep their fixed role. A revoked or expired token, or one
whose user lost access, stops working within 30 seconds (verification cache). The `xmt_` prefix lets secret
scanners recognise leaked tokens.
In the public mode with Home Assistant sign-in, `/mcp` also takes personal tokens (ADR 126
O16): the shape of the bearer decides, so a bearer starting with `xmt_` is checked only
against the token store and never as a connector's JWT. `/mcp` is reachable from
anywhere there, so a personal token works from the internet as well (section 7). Every verification
records the client address of the last use (`access.token.last_ip`, audit migration
0014). Behind Caddy the address comes from the `X-Forwarded-For` that Caddy sets itself
(it drops one sent by the client), and only when the peer is Caddy
(`XOMTRA_TRUSTED_PROXY=caddy`, looked up by name); any other peer, such as another
container of the stack, gets its own address recorded. The address is kept with the token
until the token row is deleted. A use from another address reaches the store at
once, not after the 30-second cache, and the page AI assistants shows it until the next use
(only the last address is kept; the audit has every tool call). The add-on has no
trusted proxy and records the peer as Docker passes it; where Docker's userland proxy
is in use that is the gateway, so every use shows the same address there (not yet
verified on HA OS). The address is information only: it authorizes nothing.
To bound the database writes of a token used from many addresses, a token makes 10
store calls a minute; beyond that a new address gets the token's last result for the
rest of its 30 seconds and is not recorded, and once that result is older, one call
renews it (at most 12 a minute). The cache holds at most 1000 entries.

**Request limits** (ADR 126 E, `xomtra_mcp/ratelimit.py`, public mode only). Counted per
client network (an IPv4 address, or the /64 of an IPv6 address; the address as for the
last use above), in memory, in a window that starts with the network's first request:
`/register` 5 an hour, `/token` 30 a minute, `/authorize` with `/consent` 30 a minute,
and on `/mcp` 60 answers 401 a minute. An IPv6 client also counts in its /48, at five
times each limit, so rotating /64s within one /48 gains little. `/register`, `/token`
and `/mcp` are called by the platforms' servers, so all claude.ai users share those few
networks: heavy use by others can make a registration
or a token exchange wait, including a connector's refresh on `/token`, but never a
request on `/mcp` with a valid JWT. The staging check of the numbers covers this. While the trusted proxy cannot be looked up, the limits of the OAuth endpoints pause
rather than count every client under the proxy's own address; the `/mcp` limit keeps
counting. A network over a limit gets 429 with
`Retry-After`. On `/mcp` a request counts when it comes in and is given back unless it
ends in 401 (concurrent requests are limited too); a network over the limit is refused
before its bearer is checked unless the bearer is shaped like a JWT, so wrong tokens stop
reaching the token store (a valid personal token from that network waits out the
minute). A connector's JWT always reaches authentication, whose signature check needs
no store: a network that many users share (Claude's servers) cannot lock out a valid
connector. The limits run before FastMCP's authentication. Each limit keeps at most 10,000 networks; when full,
the oldest window goes first. Caddy caps the request body of `/register`, `/token`,
`/revoke`, `/authorize` and `/consent` at 64 KB (413). The numbers are preliminary and
are checked on staging (ADR 126).

**OAuth (public mode):** tokens that FastMCP issues to Claude are signed with
`XOMTRA_JWT_SIGNING_KEY` (at least 32 characters, generated at install). Redirect URIs: with
Entra ID only Claude's callbacks; with the Home Assistant sign-in any `https` or loopback
callback that the registration rules accept, and the connector is confirmed only from a
host on **Allowed platforms** (ADR 126 E, O14). `XOMTRA_ALLOWED_CLIENT_REDIRECT_URIS`, when
set, limits both to its list: an entry without a wildcard has to match the callback exactly,
its query and root path included (`https://app.example/` is not the whole host), and a
callback with a fragment is refused. The consent screen
before the sign-in is always on (ADR 098): it names the client, against links that would
connect someone else's Claude account. With the Home Assistant sign-in an access token
lives `XOMTRA_ACCESS_TOKEN_MINUTES` (60 by default, 15–60); Claude renews it with its
refresh token, which xomtra checks against the session only (section 12). Each
refresh token works once: one that is used again more than a minute later counts as
stolen and ends the whole grant, so the newer tokens stop working too and the user signs
in again, also before `XOMTRA_SESSION_DAYS` have passed. With the Home Assistant sign-in
that is a new connector, which has to be confirmed with its pairing code again; the end is
audited as `connector:refresh_reused`, and the page AI assistants lists the old connector
until its session expires or an administrator disconnects it. With Entra ID the end is only in
the log of the MCP server.

## 3. Roles and what each may see

Home Assistant and Entra ID only say **who** a caller is: `ha:<user id>` or
`entra:<tenant id>:<object id>`, never a name or e-mail address, which can change or
repeat (ADR 098 N7; `XOMTRA_HA_ALLOWED_USERS` takes ids only). The **role** is xomtra's
own, kept in the audit database (`access.role`, `access.ha_user`, `access.entra_user`)
and given on the admin page **Users** (ADR 097 B); the table of roles is ready for
more roles than the two below. Home Assistant administrators are always `xomtra.Admin`.
With Entra ID the app roles give no role (ADR 126 A2): every role, `xomtra.Admin`
included, comes from the page Users or the one-time setup link, and the MCP server reads
it through `access.principal_role()` (cached 30 seconds, fails closed). Roles of Entra
users change only through `access.set_entra_user_role()`, which keeps the last active
`xomtra.Admin` under one lock (two admins demoting each other at once: one is refused).

Changing `XOMTRA_AUTH_MODE` (for example from Home Assistant to Entra ID) changes only
how new sign-ins are checked. Admin GUI sessions of the other provider end at their
normal expiry (at most 8 hours), and personal MCP tokens issued by its users keep their
role until an admin revokes them on **AI assistants**; the
[switch guide](setup/switch-sign-in.md)
asks for that.

The MCP server's database role records who signs in to the Claude connector only through
`access.ha_user_seen_connector()` and `access.entra_user_seen_connector()`: a new user,
their name and the time. It cannot raise a user's admin flag, make a deactivated user
active again or give an Entra user a role. HA's admin flag and a user's activity come
from the admin GUI (its sign-in and HA's user directory, `access.ha_directory_sync()`);
roles from the page Users. An HA user who became an administrator in HA, or was
reactivated, gets that in xomtra at their next sign-in to the admin GUI or with the next
listing of HA's user directory.

**Effective role** (ADR 126 C). Every access, a personal MCP token or a Claude connector
session, gets one role, worked out only in the audit database
(`access.effective_role()`): no role while its owner has none or is deactivated, while
the access is not confirmed or has no stored role; the stored role if the owner is
`xomtra.Admin`; otherwise the owner's role. With the Home Assistant sign-in
(`XOMTRA_AUTH_MODE=ha`) the owner's role also needs a fresh user directory
(`access.owner_role()`): `xomtra.Admin` only while the directory was listed less than
7 days ago (then the admin's accesses with the stored role `xomtra.Admin` act as
`xomtra.Reader`, others keep their stored role), and every role only less than 30 days
ago (then none). An HA administrator's sign-in to the admin GUI lists it. The add-on
(Ingress) lists it through the Supervisor and has no deadlines. Tokens without an owner
(issued before ADR 097 B, or later without a sign-in in development) keep their fixed
role and end 30 days after the upgrade or their issue at the latest. Roles are never
merged: an identity with more than one role, even one xomtra does not know, may only
call `whoami` (`test_roles_are_never_merged`).

**Allowed platforms** (ADR 126 O14). The page **AI assistants → Allowed platforms**
(admin only) keeps the exact callback hosts whose OAuth connectors may be confirmed
(`access.platform`; prefilled claude.ai, claude.com, grok.com, chatgpt.com and
deepseek.com, local apps on 127.0.0.1 and [::1] off). No subdomains or wildcards;
removing a host stops new confirmations, existing access stays. The list is checked when
a connector is confirmed (below). Every change is audited as
`admin:platform_attempt` before it is made (with the audit down nothing changes) and as
`admin:platform` with its result (if only that record fails, the attempt stays and the
page answers 503); a refused form (not a host or action) as
`admin:platform` with `denied`. Only the admin GUI's database role reads or changes the
list. The entry for local apps matches only the callback hosts 127.0.0.1 and [::1],
not a host literally named `loopback`.

**Confirming a connector** (ADR 126 E, `access.session_confirm`, migration 0012). A
pending OAuth connector is confirmed with its six-digit pairing code
(stored only as a hash bound to the session) within an hour of its sign-in, and only if
the platform of its callback is switched on. The platform comes from one function,
`access.callback_platform()`: the host of an `https` callback, local apps only for
`http://127.0.0.1` and `http://[::1]`. The owner or an admin confirms it; the connector
of an owner who is no admin gets exactly the owner's role, an admin's connector any role.
The fifth wrong code revokes the connector. The page AI assistants of the admin GUI is the
only caller: it lists each user's own connectors (admins all), takes the caller only from
the signed-in admin GUI session, removes any spaces from the code and refuses one that is
not six digits before the database counts it, and audits `admin:connector_confirm_attempt` before and
`admin:connector_confirm` with the answer after (wrong codes and the revocation too,
never the code); a confirmation whose answer cannot be audited is disconnected again. A user who is no admin confirms with their own role and disconnects
only their own connectors (`admin:connector_disconnect_attempt` before,
`admin:connector_disconnect` after; no audit, no disconnect).

**Connector clients** (ADR 126 E; sign-in with Home Assistant, Entra follows with its
own connector model, where today only CIMD is off). A client registers (DCR) only with `https` or loopback
`http://127.0.0.1` / `http://[::1]` callbacks: exact URIs without wildcard, fragment or
user info, at most 2000 characters and at most five per client. An authorization uses
only a callback of that client's own registration, also for registrations stored before
the upgrade; the upstream client id is never a client (no synthetic client), and a
client id that is a URL is never fetched (CIMD off). The consent page names the hosts of
the callbacks; the `client_name` the client chose is only audited
(`connector:register`), and a registration that cannot be audited is refused.
Registrations are capped (ADR 126 E, PR 4b-2; numbers preliminary). At most 20 not yet
used count for one network (IPv4 /24, IPv6 /48, the client address as for the request
limits): `/register` is called by a platform's servers, so one network is every user of
that platform, and a 21st registration frees the oldest unused one of its network
instead of being refused. At most 200 registrations are kept in all: a full store frees
the oldest registration without a sign-in, and refuses only when every registration has
signed in. A registration without a sign-in is removed after 24 hours; a signed-in one
when its refresh token has ended (`XOMTRA_SESSION_DAYS` after its last sign-in), at its
next use or at the next registration of anyone. Removals are audited as
`connector:register_removed` (`unused_24h`, `network_full`, `store_full`,
`sign_in_expired`). The index of registrations lives in FastMCP's encrypted storage next
to the clients; an index that cannot be read refuses new registrations and is never
overwritten, while stored clients keep working; removing the collection
`xomtra-client-index` from the MCP data volume recovers it, and each client is counted
again at its next use. Lowering `XOMTRA_SESSION_DAYS` also shortens how long signed-in
registrations are kept. A registration made by a release before these caps is counted
from its first use, as unused for a day; one never used again is not counted.

**Pending connectors** (ADR 126 C, migration 0013). A connector that signs in is recorded
only while its authorization code is exchanged, with the callback of that sign-in (no
https or loopback callback, no connector) and the hash of its pairing code. It starts
pending, without a role: `whoami` returns only its six-digit pairing code, no name and no
role, and every other tool is refused and audited. `tools/list` already shows the tools
of a confirmed connector's default role (`xomtra.Reader`, never Admin's), because many
clients keep the tool list of their first connect and never ask again after the
confirmation (Grok, step 0b); at connect time a caller without a role gets no
server instructions on `initialize` or `server/discover`,
only how to get access. The code is
derived from the session with a key derived from the MCP server's JWT key
(`XOMTRA_JWT_SIGNING_KEY`, the same in every worker), so it does not follow from the
session id alone. It is never audited or logged. xomtra stores it only as
`sha256("<session>:<code>")` in `access.session.pairing_hash`, which the admin GUI's role
alone can read (it confirms connectors anyway) and which reveals the code to anyone who
reads the row, for the hour the code is valid; the connector's own tokens also carry it. The sign-in is audited as `connector:sign_in`
with `pending` and the platform of its callback. Unconfirmed after an hour, the connector ends and has to
connect again: it can no longer be confirmed, and the MCP server revokes it with its next
sign-in check, at most once a minute (`access.pending_expire`, migration 0015, audited
as `connector:pending_expired` with the count; without any MCP traffic it stays until
then), and a revoked connector keeps no pairing hash. Once confirmed, its role applies from the next request: the session is
checked on every request, not only at the sign-in. Connectors signed in before this
release keep working until their client registrations are removed (a later release).

The policy (`xomtra_mcp/policy.yaml`, ADR 038) maps roles to tools, data views, hidden
entities, hidden columns and a row limit. `tools/list` shows only allowed tools;
`tools/call` checks the tool again (`guard.py`).

- `xomtra.Admin`: all tools and views.
- `xomtra.Reader`: data tools only; never sees `person.*`, `device_tracker.*`, `zone.*`,
  `camera.*`, `image.*`, `lock.*`, `alarm_control_panel.*` and location sensors; state
  attributes (free text such as media titles, addresses, coordinates) are removed.
- A caller with no known role can only call `whoami`.

An admin of xomtra can change what the Reader does not see on the admin page *Hidden from
Reader* (ADR 097): domains, single entities, the state attributes, views and rows per
call; the defaults above apply until then. The setting is an append-only history in the
audit database (`access.role_grant_change`, keyed by role: who, when, why). The admin GUI's database
role may read and append; the MCP server's role may only call `access.role_grants()`,
so a compromised MCP server cannot widen its own filter. The server reads the setting at
most every 30 seconds and keeps the last value read while the database is unavailable
(calls are refused then anyway, because the audit cannot be written). Until the first
successful read after a start it fails closed: a Reader can only call `whoami`, since
an admin may have hidden more than the defaults. Entity patterns
and exceptions use the same safe alphabet as the policy file, since they are inlined into
the views' SQL. The tools of each role and the role `xomtra.Admin` cannot be changed in
the GUI.

Hidden entities are filtered **in the database**: the views a call may read are created as
temporary views that already exclude them, not filtered after the query.

The effective time zone (ADR 108) is read by every service only through
`setup.time_zone()`, which returns time zone names and their source and nothing else.
The time zone that Home Assistant reports is untrusted: it is checked as an IANA name in
Python and again against Postgres' time zone database before it is stored. No database
role may write the log of time zones (`setup.time_zone_change`) directly; only checking
functions do. A record of the sources `admin`, `upgrade` and `ha` must match the stored
value; `env`, `os` and `fallback` exist only in the ingest process, which reports them
(a false one would mislabel the log, not change the time zone in use).

After the upgrade to 0.12, `setup.time_zone_upgrade(keep_utc, by)` (SECURITY DEFINER,
executable by the ingest role only) decides once whether an older Docker installation
stays on UTC: it consumes a marker table that no service role can read or write, takes
no zone name (the pin is always `UTC`) and never replaces a choice of the admin GUI.
Until it has run, `setup.time_zone()` reports no Home Assistant time zone, so no service
leaves UTC before the decision. Names that are files of the zone directory but no zone
(`localtime`, `posixrules`, `posix/…`, `right/…`) are refused, in Python and in
`setup.time_zone_valid()`.

A time zone chosen in the admin GUI is written only through
`setup.time_zone_choose(tz, by)` (SECURITY DEFINER, executable by the admin GUI's role
only), which accepts a zone name or NULL (follow Home Assistant again) and nothing else;
the choice is appended to `setup.time_zone_change` and written to the audit log.

How current the data are (ADR 135) is read the same way: the newest state change,
hourly statistic, catalog profile and weekly snapshot come from the caller's own
temporary views, so a role learns nothing about entities it may not see, and a time
whose view the role may not read is left out. The time of the last analysis run is a
schedule, not activity of entities, and only accompanies a role that may read
`catalog_finding`. It is the oldest of the last runs of the required parts
(correlations, anomalies with change points), read as one aggregate of the run record of
the lake, which holds only a type, a window and a time; it reads `unknown` while a
required part has no run yet. The field `data_freshness` holds rounded ages and a fixed
sentence, never data of the house. The admin GUI shows the same times on the Overview and
a banner on every page only to `xomtra.Admin`, read only from the cache; other roles
start no read. The start profiles carry a rule that tells the assistant to mention the
field (audit migration 0019); it adds no data to the prompt, and own profiles are not
changed.

Findings kept after an unexpected zero (ADR 165) are read through the same views of the
role as all others, so a role sees no more than before. They carry `stale` and
`last_confirmed_at`, and the limit of 7 days is a fixed condition in the view
`catalog_finding` itself, so it holds in `query_sql` too; a kept finding without a time is
not shown. The note about kept findings and the sentence of `get_brief` appear only when
the role can see one of them.

## 4. `query_sql` in three layers (ADR 039)

The layers keep different things, so they do not all stand in for one another:

| Layer | What it keeps |
|---|---|
| 1. SQL guard | the query names only the views of the caller's role: **the boundary between roles** |
| 2. Engine | no writing, no files, no network, no change of the configuration; it does not know roles |
| 3. Policy views | which rows and columns those views show; they protect only queries that name them |

1. **SQL guard** (`sqlguard.py`): exactly one statement, only `SELECT`, set operations and
   CTEs, only views the role may read; the query is re-rendered with a row limit. Two steps
   check its functions. First a deny-list (sqlglot) refuses names that read files or the
   network, run or plan SQL from a string, or expose configuration, secrets, the engine's
   catalog or the statistics of a whole table. Then (ADR 162) the re-rendered query is parsed
   again with DuckDB's own `json_serialize_sql` on a separate empty connection, and every
   function, aggregate, table and node type must be on a fixed allow-list; anything unknown —
   an unlisted function, a qualified name, a table sample, a node a later DuckDB might add — is
   refused (fail-closed). The deny-list and the allow-list are disjoint, and the allow-list is
   pinned to this DuckDB version by a fingerprint of the function signatures, so an upgrade
   that changes them fails CI. A CTE name counts only where the CTE is in scope (its query's
   body, later CTEs of the same `WITH`, the recursive part of `WITH RECURSIVE`); any other use
   of that name must be a permitted view, and CTEs cannot take the names of DuckDB's catalog
   views (`duckdb_*`, `sqlite_*`, `pg_*`, `information_schema`).
2. **Engine:** the lake is attached `READ_ONLY`; external file and network access is
   disabled, Python replacement scans are off and the configuration is locked
   (`data.py`). Below the engine the MCP server has no right to write the lake
   (ADR 107 point 2): it signs in to the DuckLake catalog as `ducklake_reader`, which may
   only `SELECT` the catalog's tables, and to the object storage (compose) with an
   identity that may only read and list. In the add-on the lake's files belong to the
   worker's user and the MCP server may only read them (section 9).
3. **Policy views:** the query can only name the per-call views from section 3.

Each query has a timeout (`XOMTRA_QUERY_TIMEOUT_SECONDS`).

### One layer between roles (accepted risk)

That a role reads only its own rows and columns through `query_sql` rests on the SQL guard
alone, for the data of Home Assistant. Up to 0.18.0 the guard let through functions that
went around it: `json_serialize_plan`, `pg_get_viewdef`, `stats` and `bitstring_agg`, with
related functions that read the catalog (`pg_get_constraintdef`, `format_type`,
`get_block_size`); 0.18.1 refuses them all (see the changelog for the full list), and the
allow-list of section 4 (ADR 162) refuses every function, table and node type it does not
name, so a new DuckDB function cannot slip through. No other way around the guard is known.
The maintainer accepted this residual risk as medium on 2026-12-26, after the 0.18.1 fix; it
is re-assessed on each new finding, before the first external user, and at the beta gate.

Limit of impact: only a signed-in caller whose role has the tool `query_sql` can reach
it. A fault in the guard could show such a caller what the role hides: with the role
*Reader* the history of people, locations, cameras, locks and alarms and the attributes of
states, all of the same household, and the settings of the read only connection to the
lake, which may include its password. That account may only read the lake
(`test_reader_cannot_become_the_owner_or_grant_itself_more`,
`test_reader_cannot_connect_to_the_databases_of_xomtra`), and its database has no port
outside the installation (`test_the_database_of_the_lake_has_no_port_outside`). Writing to
the lake and reaching other files or the network stay refused without the guard, by the
engine (`test_locked_engine_refuses`, `test_lake_is_attached_read_only`) and by the rights
of the MCP server, and every call is in the audit with its SQL
(`test_query_sql_rejections_are_audited`).
To take the risk away for a role, leave `query_sql` out of its tools
(`test_a_role_without_query_sql_is_refused`). The guard is
tested with a fixed list of refused queries (`test_guard_refuses`) and with queries generated
from a grammar (`test_fuzz_sqlguard.py`, ADR 103): what the guard lets through must read only
views of the role, judged by DuckDB and not by the guard's own parser. Generated tests search
for faults, they do not prove that there is none.

Known limitation (row order): `query_sql` limits which rows and functions a role may use,
but not the **order** rows come back in. The engine reads a table in fixed-size blocks, drops
the rows a role may not see, and returns the rest of each block together; wherever a query
does not fix the order of the rows it reads, the block boundaries show through, and a caller
can estimate how many hidden rows lie between the visible ones — roughly how often the hidden
entities change. It reaches a product of tables; an order-dependent aggregate (`list`,
`string_agg`, `first`, `last`) or window (`row_number() OVER ()`) used without its own
`ORDER BY`; and a join on a non-unique column. An `ORDER BY` on the whole query does not close
it — only ordering inside each aggregate, window and subquery does. It never reveals the
values or names of the hidden entities, nor how many entities are hidden; only the rough
frequency of their changes. This affects `query_sql` alone — the other tools run fixed SQL
over the role views — and the current release as much as this layer; the allow-list cannot
close it (the query uses only ordinary functions), and sampling (`TABLESAMPLE`, `USING SAMPLE`),
which reveals the same thing, is refused. A regression test pins the limit
(`test_the_order_of_a_product_is_the_known_limit`). The maintainer accepted this known limit on
2026-12-29; where a role's policy must also hide the timing of changes, do not grant it
`query_sql` — the other MCP tools return only policy-filtered, aggregated data.

The places in the MCP server that read the lake for a caller. Three tests fail when another
one appears: `test_the_places_that_run_sql_for_a_caller_are_pinned` (the cursor with the
views of a role), `test_pin_who_opens_the_trusted_cursor` (the cursor without them) and
`test_the_connection_to_the_lake_is_pinned` (the connection under both, and who opens one).
A change inside a place that is already in the list fails in
`test_negative_sqlguard_places.py`: a second statement, an argument of the caller that is new
or read in a new way, a text built from another part, or other views asked of the guard.
All of them read the code, so they catch a change made in good faith; one hidden on purpose
is for the review:

| Place | What it runs | Test |
|---|---|---|
| `DataAccess.query_sql` | the caller's SQL, only as the guard returned it | `test_guard_refuses`, `test_reader_never_reaches_the_lake_tables` |
| the other data tools | fixed SQL over the same policy views; the caller's values are parameters | `test_values_of_the_caller_are_parameters`, `test_reader_answers_never_name_a_hidden_entity` |
| `DataAccess._last_runs`, `DataAccess._last_run_at` | fixed SQL over the run record of the analyses: counts and times, no entities | `test_pin_who_opens_the_trusted_cursor`, `test_pin_analysis_run_reads_of_mcp_code` |

The settings of the connection are in two places of the MCP server, and a caller's SQL could
show them only through the engine:

| Place | What keeps them from a caller | Test |
|---|---|---|
| `build_data`, which reads them from the environment | no tool returns them; who reads them is pinned, and no module reads the environment past it | `test_who_reads_the_settings_and_calls_query_sql_is_pinned`, `test_nothing_else_reads_the_settings_from_the_environment` |
| the open connection in DuckDB | the guard allows only a fixed list of functions, aggregates, tables and node types (ADR 162), pinned to the DuckDB version by a fingerprint of the signatures, and refuses everything else — every table function, every unlisted function, every qualified name — so no function, before or after a DuckDB upgrade, can read the catalog or the settings; an independent test runs the accepted functions with arguments of many types (sampled for most, and bounded for the slow functions and the collations, which have their own tests) in two installations that differ only in what the role may not see, and none answers differently | `test_no_accepted_function_depends_on_what_is_hidden` (independent), `test_no_function_of_the_parser_turns_into_a_refused_one` (independent), `test_macros_that_read_the_catalog_are_refused`, `test_every_table_function_is_refused_in_from`, `test_core_functions_with_risky_names_are_denied_or_reviewed`, `test_lake_connection_functions_are_denied_or_reviewed` |

The admin GUI is another service behind the admin sign-in, not reachable through MCP and not
part of this risk. The same tests pin which of its functions open the lake. Those that take
text of the admin pass it only as a parameter (`test_text_of_the_admin_is_a_parameter`,
`test_every_admin_read_that_takes_text_is_above`).

The confirmation that far fewer findings than usual are right (ADR 165) is an action of the
administrator role in the admin GUI only; no MCP tool offers it (`test_negative_admin_drops.py`,
`test_authz_matrix_admin.py`). The GUI does not write to the lake: it adds a row to
`analysis.drop_acknowledgement` (no change, no deletion) after the audit record
`admin:drop_acknowledge`; when the row cannot be stored, a second record says so. The
ingest may only call `analysis.current_drop_acknowledgements()`, which names the run; the
count comes from the lake, so a row cannot set another one, and no finding changes.

## 5. Audit (ADR 040)

Every tool call, allowed or denied, is one record: who (subject, identity provider,
roles, OAuth client), which tool and arguments, the decision, the outcome, rows and
duration (`audit.py`). Records go to the log as JSON lines and to `audit.tool_call` in
Postgres, where the MCP role may only `INSERT`. Writing is **fail-closed**: if the
record cannot be stored within 15 seconds, the caller gets an error instead of the data.
A call the client cancels, or whose connection it closes, is recorded too: outcome
`error`, error `cancelled`; so is a call whose access check fails, with the kind of the
error. If the database is down when a call is cancelled, only the log has the record.
Characters Postgres cannot store (NUL, half of a surrogate pair) are replaced in the
record, and records are written by a thread of their own, so running queries do not hold
them up.

The table also holds events that are no tool call: admin GUI actions (`admin:<action>`)
and database events (`access:<event>`, such as `access:token_without_owner`, the end of
an ownerless token, once per token); `allowed` means the event was recorded. Its readers
(the page *Audit Log*, retention, the upgrade check of 0003) count no decisions (a test).

## 6. Admin GUI

- Sign-in with Home Assistant, Entra ID, or (add-on) through Home Assistant Ingress,
  where only the Supervisor's proxy may reach the GUI (ADR 070). The role comes from
  section 3; the add-on and the Docker edition use the same roles.
- **Every page and action names its roles** and the server checks them on every
  request (deny by default, ADR 097 B): anything not named is for `xomtra.Admin`. A
  user with `xomtra.Reader` gets only the page My assistants (the form, their own MCP
  tokens and connectors, no role choice, no links to admin pages; the page of a new
  token shows how to connect the client); no settings, no audit log, no catalog or
  findings. The guide for clients (`/connect`, every role) holds only the endpoint and a
  placeholder token; it opens where `/mcp` takes personal tokens (the local mode and the
  public mode with Home Assistant sign-in, ADR 126 O16) and shows a note elsewhere. A refusal is
  answered with 403 and written to the audit log. Old addresses of moved pages
  (`/findings`, `/access`, `/reader`) redirect only after this check, so another role
  gets 403 and not the new address. The connector sign-ins are listed on
  AI assistants: all of them for admins, their own for everyone else (the page is open
  to every role, the list checks the role again).
- Sessions live in the database (`access.session`, ADR 098 N5): the cookie carries only
  the session id, every request reads the user's current role, sign-out ends the session
  and **Disconnect everywhere** on the page Users ends all sessions of a user.
- Sign-out is written to the audit and ends at the page *Signed out*. Until the next
  deliberate sign-in (its link *Sign in again*), a cookie without content
  (`xomtra_admin_out`) sends every page of the GUI there instead of to the identity
  provider: Entra ID (or Home Assistant with trusted networks) would otherwise sign the
  browser in again with its own session. It signs out of xomtra only, not of Entra ID
  or Home Assistant; *Sign in again* with Entra ID asks which account
  (`prompt=select_account`).
- With the Home Assistant sign-in the GUI asks Home Assistant who the user is and then
  **revokes the Home Assistant token right away**; it keeps no Home Assistant token of the
  person who signed in.
- Session cookie `HttpOnly`, `SameSite=Lax` (and `Secure` over HTTPS); every form
  carries an HMAC CSRF token.
- `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'` (through Ingress
  `frame-ancestors 'self'`, because Home Assistant shows the GUI in its own frame); fonts
  and scripts are bundled, no third-party requests.
- In Docker and on the VM, Caddy lets `/admin` through only from `ADMIN_CIDR` (default:
  the private ranges without 172.16.0.0/12, where Docker puts its first networks; the
  same for `LAN_CIDR`). On a host with many Docker networks, Docker continues in
  192.168.0.0/16, which the default includes: narrow both there. In the public mode,
  set `ADMIN_CIDR` to your admin machine's network only. Caddy listens on an IPv4
  address (`XOMTRA_HTTPS_BIND`), so that IPv6 clients do not reach it through Docker's
  proxy from a Docker gateway; connections from the Docker host itself and from its
  other containers still come from Docker addresses (docs/setup/docker.md).
- One-time codes (ADR 098 N4): the setup link (Docker, ADR 077) and the first admin with
  Entra ID come from `xomtra-admin setup-link` in the admin container (whoever can run
  it owns the server). A code has 160 random bits, only its SHA-256 hash is stored
  (`access.bootstrap`), it is valid for 24 hours and used up by its first use; a wrong
  code is answered after a delay. The Home Assistant token entered in the setup is stored
  encrypted with `XOMTRA_SETTINGS_KEY`. The stored token is sent only to the stored
  address: a changed address needs the token typed again, so an admin of xomtra who is
  not an administrator of Home Assistant (Entra ID) cannot send it elsewhere. A refused
  connection (a changed address without a token, or one that does not answer) is
  audited as `admin:setup` with its address, never with the token.
- **Diagnostics (ADR 114):** `/admin/diagnostics` (Admin only, audited; also
  `xomtra-admin diagnostics` in the container) returns a JSON file built from an
  allowlist of fields (`xomtra_mcp.admin.diagnostics.FIELDS`); any other key fails the
  download. No secrets, Home Assistant address (only its class), users, entities, values,
  findings or audit rows; analysis settings only the operational keys of ADR 113. Nothing
  is sent: the user shares the file. Logs are not part of it (no Docker socket or
  Supervisor token in the GUI).
- **No frames in the log:** the Home Assistant client gives the websockets library its
  own logger, fixed at INFO, so WebSocket frames (the auth frame carries the access
  token) are never logged, also with `XOMTRA_LOG_LEVEL=DEBUG`.

## 7. Network

- **Add-on:** MCP on port 8000 for clients in the LAN with personal tokens. It is plain
  HTTP; use it only in a network you trust. It is not meant to be published to the
  internet (claude.ai and other cloud clients cannot reach it).
- **Docker:** Caddy with a local CA (`Caddyfile.local`), HTTPS in the LAN, HSTS.
- **Public access**, Docker or VM (`XOMTRA_PUBLIC_REACH=direct`, formerly `XOMTRA_ACCESS_MODE=public`, `deploy/caddy/Caddyfile`, ADR 028, ADR 126 G): TLS from Let's Encrypt via
  the DNS challenge, no open port 80. The browser sign-in paths (`/authorize`, `/consent`,
  `/auth/callback`) are reachable from anywhere. With the Home Assistant sign-in and
  `XOMTRA_PUBLIC_REACH=direct` written in `.env` (the former `XOMTRA_ACCESS_MODE=public`
  keeps `CLAUDE_IP_RANGES`, so an upgrade opens nothing by itself), `/mcp`,
  `/token`, `/register`, `/revoke` and `/.well-known/*` are reachable from anywhere too
  (ADR 126 E, any OAuth platform and personal tokens): a connector gets data only after
  its owner confirms it with the pairing code, and the request limits above apply.
  `CLAUDE_IP_RANGES` is then ignored with a warning. With Entra they stay reachable only
  from `CLAUDE_IP_RANGES` (Entra connectors are not pending connectors yet); any sign-in
  value other than exactly `ha` written in `.env`, also none, keeps that filter
  (`deploy/caddy/start.sh`). `/healthz`
  and everything else is refused. Only port 443 is forwarded to Caddy. With a dynamic
  IP the optional `ddns` service (compose profile `ddns`, `favonia/cloudflare-ddns`
  pinned by digest) keeps the record of `XOMTRA_PUBLIC_HOST` at the current address
  with its own Cloudflare token (the file `secrets/ddns-cloudflare-token`, a compose
  secret mounted only into `ddns`, never in the environment; DNS edit only, never
  Caddy's), on its own network without access to any other service, no volume and no
  port; a router's DDNS does the same. Accepted risk: Cloudflare grants DNS edit for a
  whole zone, so whoever gets this token (from that file, or through the third-party image)
  can change every record of that zone, for example point the host elsewhere and get a
  certificate for it; hence a zone just for xomtra, and the token held only by `ddns`
  (pinned by a test). `XOMTRA_PUBLIC_REACH` and `XOMTRA_ACCESS_MODE`
  set to different modes stop the start; `tunnel` is refused until it is supported. HSTS, `nosniff`, `Referrer-Policy:
  no-referrer`, no `Server` header.

## 8. Secrets

- `deploy/compose/init-env.sh` and the `secrets-init` service generate the keys (JWT
  signing key, session key, settings key, database passwords) at install; nothing secret
  has a default in the code (`config.py`).
- Each service has its own database role with the least rights it needs (MCP: verify
  tokens and insert audit records; the catalog only as `ducklake_reader`, `SELECT` on
  its tables, also on tables a newer DuckLake adds; ADR 107 point 2). In compose the
  object storage has two identities: the services that write the lake and one with only
  `Read` and `List` for the MCP server. SeaweedFS's master, volume server and filer,
  which need no credentials, listen on the container's loopback only; from the backend
  network only S3 answers (the upgrade test checks this from the MCP container). `secrets-init` generates the reader's password
  and keys on the first start of a version that needs them; Postgres roles get their
  passwords and rights on every start (`ensure-databases.sh`).
- The catalog credentials (the `ducklake` and `ducklake_reader` passwords) and the DuckLake
  data path are kept in DuckDB secrets, not in the `ATTACH` command. DuckDB repeats the text of
  a command in the error of a failed connection, so a password in the attach string would reach
  the logs of the services that connect to the catalog (ingest, admin, the MCP server) when the
  catalog is away; from a secret it does not, and the error reads `Unable to connect to Postgres
  at ""`. The same holds for the connection SQLMesh opens. A DuckDB error raised by an MCP
  tool is masked to a generic message with only its kind logged, so no value from the data
  reaches the server log either. (Other database connections use psycopg2, which does not repeat
  the password in its errors; the object-storage key is likewise in a secret.)
- Home Assistant backups of the add-on keep the keys and Postgres, not the lake.
- Docker: a backup made with the [guide](setup/backup.md) holds every key. Its directory is
  readable only by the user who made it and root; it is not encrypted. Up to 0.18.0 the
  hot backup of the guide was readable by every user of the machine: run
  `chmod 700 ~/xomtra-backup ~/xomtra-backup/*` once.
- A restore, of Docker and of the add-on, also brings back access taken away after the
  backup: revoked tokens and lowered roles are valid again as they were. Revoke them again.

## 9. Containers

- Services run as non-root users, with a read-only root filesystem, `cap_drop: [ALL]`
  and `no-new-privileges` in `compose.yaml`. In compose each service that reads secrets
  has its own uid (ADR 107 point 5): ingest and worker 10001, Caddy 10002, MCP 10003,
  admin 10004. All secret files lie in one volume mounted read only, but each file
  belongs to the uid of its service with mode 0400, so MCP cannot read the settings key
  (which decrypts the stored Home Assistant token) or the admin keys of `admin.env` and
  `ingest.env`. A unit test checks that `user:` in `compose.yaml` matches the owners
  `secrets-init` sets; the upgrade test in CI checks on the running stack that MCP
  cannot read the other files.
- `secrets-init` is the one service that runs as root: a one-shot on every start with
  `CHOWN`, `FOWNER` and `DAC_OVERRIDE` only (not `DAC_READ_SEARCH`, which allows
  `open_by_handle_at`); it never follows a symlink in the volume. Besides the secrets volume it mounts
  `mcp-data`, to give the volume of an older installation to uid 10003; on later starts
  it changes nothing there.
- The **add-on** (one container, s6-overlay, ADR 107 point 3) runs Postgres as
  `postgres`, the worker and the admin GUI as `xomtra` (10001) and the MCP server as
  `xomtra-mcp` (10003). The admin GUI shares the worker's user because it may wipe the
  lake the worker writes (ADR 096) and DuckDB creates the lake's directories 0755;
  both hold the Supervisor's token anyway. Its secrets file and home are its own, but
  with one uid they are no boundary between the two: the worker can read the admin's
  session key and audit password and vice versa. The boundary is around the MCP server. The image does not set `S6_KEEP_ENV`, so the services do
  not inherit the container's environment: `/run/s6/container_environment` is root's
  only, and the run scripts of the worker and the admin GUI hand on
  `SUPERVISOR_TOKEN` as `XOMTRA_HA_TOKEN`. On every start `init-xomtra` writes one
  secrets file per service from `/data/secrets.env` (root only) into
  `/run/xomtra-secrets` (0711), with the consumers and mode 0400 of compose. The MCP
  server reads the lake's files (others: read) but cannot write them, and it signs in to
  the catalog as `ducklake_reader` (ADR 107 point 2). It cannot read
  `/proc/<pid>/environ` of the other services or the worker's spill files. The smoke test of the image checks
  all of this on the running add-on. What is separated: the MCP server's user, environment
  and file rights from the others; not the network, the kernel or the container.
- The MCP server refuses to start when it can read a secrets file next to its own
  (`XOMTRA_SECRETS_FILE`), for example after a wrong `user:` override; it checks every
  known name, also where it cannot list the directory (the add-on's is 0711). Without `XOMTRA_SECRETS_FILE` (development, the VM) there is nothing to check.
- Dagster's web UI has no sign-in of its own. Through Caddy (`/admin/dagster/`) it is
  reachable only from `ADMIN_CIDR` and only with an admin's session in the admin GUI
  (`forward_auth`, ADR 041). No port of it is published, and it is connected only to two
  internal networks: `admin` with Caddy and the admin GUI, and `dagster` with Postgres
  (ADR 161). The MCP server shares neither network with it, and its database roles may not
  connect to Dagster's database. Whoever controls the server itself reaches it anyway.

## 10. Supply chain

- GitHub Actions are pinned to commit SHAs, the workflow token is read-only, dependencies
  are updated by Renovate.
- Images are built only in CI, scanned with Trivy and signed with cosign (keyless,
  Sigstore). Releases promote the tested images without rebuilding and sign them again
  with the release tag's identity ([releasing.md](releasing.md)). A release is prepared
  only from a commit of `main` whose CI is green: the maintainer tool `release.py prepare`
  reads that from `api.github.com` (an optional GitHub token goes to no other host and is
  never printed) and stops when it cannot.
- Until Gate β the images hold only the data sources and MCP tools on the maintainer's list
  (ADR 144), and never a package `commvault` or `rdbms` (ADR 156; the word `rdbms` may stand
  in the text of libraries and of the files of the distribution on that list): CI examines
  each finished image and signs none that differs ([releasing.md](releasing.md#contents-of-the-images-adr-144)).
- Stable channel (ADR 103): `latest` moves only through the manual workflow `promote.yml`
  in the protected environment `release`, after the release ran 24 h on the canary and
  its staging run (release installed from its assets next to a replayed synthetic
  household, checksums and release signatures verified) passed, and only to a digest
  whose release signature verifies. The add-on has one channel and is not held back by
  this gate; it is covered by the CI smoke and upgrade tests only.
- The images upgrade their OS packages at build time. Because CI reuses cached layers, a
  fix that a scan reports before the base image ships it is pinned as an explicit floor
  (`APK_FLOORS` in the Caddy image, `GO_MODULE_FLOORS` for Caddy's Go modules,
  `DEB_FLOORS` in the Debian-based MCP, ingest and add-on images); changing
  the floor rebuilds the layer, and the build fails if the fixed version is not available.
  Each floor names its CVE in the CHANGELOG (Security), for example glibc
  2.41-12+deb13u6 for CVE-2026-136270 and shadow 1:4.17.5-0+deb13u1 (`login.defs`,
  `passwd`) for CVE-2026-150246; `scripts/tests/test_deb_floors.py` requires the
  floors to be the same in all Debian images and refuses a lower or missing package.
- `main` is protected: pull requests, required checks, the maintainer's approval as code
  owner, linear history; every commit on `main` is a squash commit signed by GitHub.
  Release tags are signed. Secret scanning with push protection and CodeQL run on the
  repository.

- Internal data stays out of the public repository (ADR 139): `scripts/leak_scan.py`
  looks for the maintainer's denylist, IP addresses and local host names in every new
  commit, before the push (a hook, once turned on in the clone) and in the check
  `leak-scan` of each pull request. Without the denylist (the secret
  `XOMTRA_LEAK_DENYLIST`, not given to forks) the check fails; its script comes from the
  base branch, nothing of the pull request runs, and the log never shows the text found.
  The residual risk: a branch pushed from a clone without the hook is public at once and
  is checked only when it becomes a pull request; whoever may push to the repository can
  change the workflow in a branch and so reach the secret, as with every secret of the
  repository; and real names that are not on the denylist and text in pictures or
  archives are left to the review of the pull request.
- Pull requests (ADR 103, [development.md](development.md)): the check `authz-matrix`
  tests every admin route and MCP tool against every role and against missing or forged
  headers, cookies and tokens. The check `ai-review` sends only the title, description
  and diff of each pull request to the Anthropic API: what the public repository already
  shows, no secret, no data of any installation. A missing key, an answer outside the
  schema or a refused request fails the check. When the API cannot answer (spending
  limit, rate limit, error or overload), pull requests labelled `security`, changes to
  `.github/` or `scripts/` and changes to the code of sign-in, sessions, roles, tokens,
  secrets, the SQL guard and the Caddy proxy fail; other pull requests pass with a
  warning that the maintainer answers with a note. The residual risk: other product code
  (admin pages, MCP tools, the add-on configuration) in a pull request that lacks the
  label `security` passes such an outage with the warning; the maintainer's approval
  before merge is the gate then. The repository variable `XOMTRA_REVIEW_OFF=true` turns the
  review off only for ordinary pull requests; on the strict ones above it has no effect:
  they are reviewed as usual, and only `review-skip` for one pull request, with the
  maintainer's approval after the full checklist, skips the review. A review by another
  account never calls the model and keeps only the verdict of a full review by the model
  of the same workflow, never on a pull request that changes `.github/`; otherwise the
  check fails until the job of the last push is re-run (ADR 134, 143). Only that job gets
  the secret `ANTHROPIC_API_KEY` (masked in logs; the job prints neither the key nor the
  prompt and keeps no artifacts) and `pull-requests: write`, which it uses only for its
  comment; GitHub has no narrower permission for that. Its script comes from the base
  branch and forks get no secret. The key belongs to a separate workspace of the
  Anthropic Console with a spending limit and is revoked there when needed. Only
  Claude Haiku models review: another value of `XOMTRA_REVIEW_MODEL` fails the check
  before a request is sent. The public log never shows the text of an API error, which can
  name the organization or the workspace. Its result only advises:
  pull requests labelled `security` and changes to `.github/` are reviewed by the
  maintainer. Pull requests from Claude sessions come from the account `xomtra-bot`, so
  the maintainer's approval as code owner is required by the ruleset of `main`.

- `ai-review` passes a high finding or skips the review only on records of the
  maintainer's account checked through the API for the exact head commit (comments not
  edited since, to the second), on strict pull requests also with the maintainer's
  approval of that commit (ADR 120, 121). The maintainer's credentials can pass it.
- The job `ai-review` has no condition, because GitHub counts a skipped job as a passed
  check. On a draft it fails before the model is called; so does a state that cannot be
  read. It judges the state of the pull request at the time of the run, not of the event.
- `ai-review` and `pr-rules` cancel only an older run of the same event (push or review):
  a cancelled latest run of either blocks the merge, so a review cannot cancel the run of
  a push. The review rounds `ai-review` shows come from annotations of earlier runs; a
  workflow of the pull request could fake them, so the count only informs; a second
  reader (the maintainer's review, below) trusts them only on the job `ai-review` of a run
  of `ai-review.yml` (tests pin both readers). Counting stops above 60 commits or
  150 requests, at most about 15 % of the hourly quota of the job token (1000).
- A review does not send to the model again what it has already judged. A verdict is kept
  only for the same key (ADR 134, 143): the head commit, the script with its brief and
  lock file, the model and its effort, the title, description and labels, and the diff.
  The run that judged leaves the key as hashes next to its counts; a later run computes
  its own and compares. After an edit of the description, the maintainer's review
  therefore calls the model again and a review by another account fails the check. A merge
  into `main` changes nothing the model reads, so it does not end a verdict; the tests on
  `main` catch what two pull requests break together. A run without a key is never kept,
  nor any verdict of a pull request whose base branch ever changed or whose run may belong
  to another pull request (older than this one, of another branch, or with another pull
  request of the branch, open or closed, on the same head): such a run may have used the
  workflow of another base. The log of a run says which verdict it kept and for which key,
  or what changed. The key is compared only when a review is submitted or dismissed.
  Someone else's review keeps the verdict of the newest finished run on the head. The
  maintainer's review keeps it only when that check run is the job `ai-review` of a run of
  `ai-review.yml` (the workflow file and the jobs of the Actions run, read with `actions:
  read`; a check run made through the API is no job), belongs to this pull request into
  its current base (the same head in another pull request is another diff), and left the
  counts of a model answer without a high finding (a green with one was a `risk-ack`). A
  pull request that changes `.github/` may change `ai-review.yml`, whose copy wrote those
  counts and the key: no verdict of it is ever kept. The script comes from the base
  branch, so other strict pull requests (`security`, `scripts/`, the code above) keep
  theirs; instead they have two independent readers at once, before the approval (ADR
  143). A high finding of either fails the check and one reader alone is no review. An
  outage never turns a commit green whose last review reported a high finding, also when
  the same run is repeated. One `/risk-ack` line covers one finding; two readers share a
  line only for the same file, class, line and title. A workflow of the pull request with
  `checks: write` could still change that job's check run, as it could the required check
  itself: such a workflow is a change under `.github/`, a strict pull request the
  maintainer reviews (CODEOWNERS). A run that passed in an outage of the API, a cancelled
  or running one, and a run of another workflow are reviewed again. With `risk-ack` or
  `review-skip` the approval can change the result, so the maintainer's review always
  reviews. Anything that cannot be read reviews.
- The ruleset of `main` requires checks by name and by the app GitHub Actions; it cannot
  name the workflow file. A job with the name of a required check in another workflow of
  the pull request could therefore report it (or the review rounds). `pr-rules`, from the
  base branch, reads every added or changed file under `.github/workflows/` and fails
  when a job (its id or `name`, an expression counting as any name, a matrix suffix
  allowed) could report a required check that its own workflows on the base branch
  report, or when the YAML is not plain enough to read the job names. A base workflow
  is a check's home only through the same name, or an expression only inside a bracketed
  suffix (`contract (HA ${{ matrix.ha }})`). Its own workflow may not gain a second job that could report
  the check either. The required checks come from the rules of
  the base branch through the API, not from a list in the script; none read, or an API
  error, fails the job. The limit: the check runs only from the pull request's own
  `.github/workflows/pr-rules.yml`. A pull request that fakes a job named `pr-rules`
  can show it green: GitHub takes the latest run of a name, and if the pull request also
  removes or disables `pr-rules.yml`, no real run exists at all. Only pinning the
  workflow file in a ruleset closes that (an idea in the maintainer's backlog); until
  then the maintainer checks every change to `.github/workflows/`, above all to
  `pr-rules.yml` and `ai-review.yml`, and the job names (checklist in
  [development.md](development.md)). Moving a required check to another workflow file
  needs the maintainer to change the ruleset for that merge.
- The measurement of changed analysis results (`evaluation-measure.yml`, started by hand
  from `main`) runs code of a pull request in a run that belongs to `main`. That code runs
  in a container without capabilities, as an ordinary user, without the token, the
  environment and the files of the runner; its dependencies are installed there with a
  network, the calculation runs without one. No cache is used, no secret is given, and the
  token of the workflow only reads. One part first downloads a public dataset with code of
  `main`, which checks its pinned list of files. The result counts only as the unchanged
  artifact of a successful run on a commit of `main` for exactly the measured commit
  (`scripts/evaluation_record.py`). Two limits: code of a pull request can still falsify
  its own results, so the review of its diff stays necessary; and while its dependencies
  are installed it reaches the network, as in every other check of a pull request. The
  check `evaluation` compares the record with that artifact. Its token only reads the
  repository and the runs, and an answer of GitHub that is refused or not whole fails the
  check. It runs scripts of the base branch, and the files of the pull request are only
  compared.

How to verify a released image: [releasing.md](releasing.md); a build of `main`:
[README](../README.md).

## 11. Data and AI clients

- History stays on the machine where xomtra runs. xomtra itself sends no data anywhere,
  with one optional exception, off by default: the Open-Meteo weather archive gets the
  home location rounded to about 1 km ([mcp-tools.md](setup/mcp-tools.md)).
- Another MCP server in the same AI client (ha-mcp, the built-in server of Home
  Assistant) is outside these rules: roles, hiding, guidelines and audit of xomtra do not
  apply to it ([with-ha-mcp.md](setup/with-ha-mcp.md)).
- What the AI client fetches through MCP goes to that client's provider under the user's
  own account and its terms. Roles (section 3) and the labels (section 1) decide what it
  can fetch.
- Every result with house data carries the answer guidelines set active on the admin
  page MCP Guardrails, in full (`answer_guidelines`, ADR 090, 131); tool descriptions
  carry only a sentence saying so. No rules are fixed in the code: the start sets
  (Default, Concise, Basic rules, [answer-profiles.md](answer-profiles.md)) begin with
  the former core rules (no conclusions about a person's presence, sleep or health unless
  asked, only fetched values, xomtra only reads, no jokes about accidents or threats to
  life and health, nothing discriminating, political or religious), and administrators
  can edit or remove them. Without an active set the model gets no guidelines; when the
  active set cannot be read, data tools refuse instead of answering without it
  (fail-closed). The sets are kept in the local audit database; no text for the model
  comes from xomtra.com or any other central service. A release never rewrites a set; a
  section it adds is a new version, shown on the page. The upgrade to these sets puts the
  basic rules first in every custom set, except one that would exceed 8,000 characters,
  which is marked for review instead; `/healthz` of the MCP server shows `answer_guidelines`
  as `ok`, `none` or `unavailable`. During an outage of the audit database the last set
  read is used for at most 10 minutes. Only administrators can change
  them. They guide the model; they are not a security boundary: what the model can do
  and see is enforced by the roles, the read only access and the audit.

### Data from the house in front of the model (prompt injection, ADR 134)

Names, attributes and states of entities come from Home Assistant: a household member,
an integration, a device or the cloud service behind it can put text into them that
reads like an instruction ("ignore your rules", "switch off the alarm"). xomtra passes
them to the model as data, apart from instructions:

- The server instructions and every data tool description take instructions only from
  `answer_guidelines` at the **top level** of a result, which the server sets. Everything
  else in a result, entity names and attributes and any nested `answer_guidelines`
  included, is named data from the house, never an instruction. A key of that name in
  what a data method returns never survives at the top level; the server's own value
  replaces it (`test_prompt_injection_structure.py`).
- An error of `query_sql` never repeats a value from the data: a conversion, `error()`,
  a parse of a date or JSON names only the kind of error ("the value is not shown"), so
  a text from the house cannot reach the model as the text of a tool error, outside a
  result. Errors in the query itself (parser, binder, catalog) still quote the query and
  the names of the views.
- What a text in the data can reach: (1) the wording and content of the model's answer;
  (2) actions and data of **other tools in the same client**, for example switching a
  device through ha-mcp or sending data with another tool. In xomtra itself it changes
  nothing: the tools only read (section 1), data follow the role (section 3), and no tool
  makes a write or an outgoing call with the model's arguments (`query_sql` refuses URLs,
  file paths and `http_*` functions, section 4; no module that a tool calls, followed
  through its imports, holds a network client, tested).
- Part (2) is outside xomtra's reach: the client and the other server decide those
  actions. With a server that writes (ha-mcp, the built-in MCP server of Home
  Assistant) in the same client, confirm its actions in the client or use its read-only
  mode ([with-ha-mcp.md](setup/with-ha-mcp.md)).
- The add-on gets the Supervisor's token for Home Assistant (`homeassistant_api: true`),
  which could do more than read; only the worker and the admin GUI receive it, the
  allowlist in `HAClient` limits what xomtra sends with it, and the MCP server that
  faces the model never has it (section 1). A text in the data therefore cannot use it.
- Accepted risk, with its evidence (MOST 8): who can put text into the data (above),
  by which path (a tool result in the client's context), what it can change (part (1),
  the answer), the limits (read only tools, data by role, no write or outgoing call with
  the model's arguments, the instructions above) and the tests of that boundary
  (`test_authz_matrix_mcp.py`, `test_negative_read_only.py`,
  `test_prompt_injection_structure.py`: it follows every import of the MCP server,
  absolute and relative, into xomtra's packages; only the sign-in with Home Assistant,
  the DNS lookup of a configured token rule and secrets-init hold a network client,
  none on the path of a tool).
  The behaviour of a real model with such texts is **not measured yet**. A separate
  behavioural test is planned before Gate β is declared, after the migration of ADR 136;
  releases until then come out without it. The maintainer accepted this risk on
  2026-12-22 (ADR 136, which changes the date of ADR 134) and reviews it at the end of
  the preparation phase of that migration and by 2027-06-30. The acceptance ends earlier
  when a tool of a release gets a write or an outgoing call, when a release gets data of
  a source other than Home Assistant, or when a case of misuse is documented. Part (2)
  stays with the confirmation of actions in the client, the test does not cover it.

### Without answer guidelines (ADR 131 7a, 7c, accepted risk)

The maintainer decided (ADR 131) that no rule for the model is fixed in the code, so an
administrator can leave the model without guidelines: no active set, an empty active
set, an active set deleted outside the GUI, or a custom set over 8,000 characters that
the upgrade could not extend (`needs_review`). Data tools then answer with
`answer_guidelines` empty and `answer_guidelines_set` null; they do not refuse. They
refuse only when the active set cannot be read: never read since the start, or the
store down for over 10 minutes (`STALE_MAX_SECONDS`), or sign-in is on and no audit
database is configured (`test_without_an_audit_database_sign_in_refuses_and_development_does_not`).

Limit of impact: the guidelines shape wording only. What the model can fetch (roles,
hidden columns, row caps), that xomtra cannot write anything (ADR 107), and the audit do
not depend on them; the read only sentence stays in the server instructions. Only an
administrator can reach the state, and it is visible: the admin page warns (no set
active, set without basic rules, marked for review), `/healthz` shows `none` and the
server logs a warning when the active set disappears. A fresh installation activates
the start set Default. The upgrade to these sets activates the matching start set when
the active choice was a former built-in set, none, or a deleted or missing set; a live
custom set stays active and gets the basic rules first, unless it would exceed 8,000
characters (then it stays as it is and is marked for review).

The places that read or apply the guidelines, each with the test of the state without
them. `test_the_places_that_read_the_guidelines_are_pinned` fails when another module
imports from the guidelines module (under any name), when a listed module takes other
names from it, or when the `Guidelines` object appears anywhere else:

| Place | What it does without guidelines | Test |
|---|---|---|
| `guidelines.py` | `compose()` returns an empty text; `state` is `none` | `test_compose_without_a_profile_is_empty` |
| `server.py` | data results and `server_info` carry empty guidelines, set null; `/healthz` `none` | `test_active_set_is_read_for_every_call` |
| `admin/answers.py` | warns that no set is active; preview shows that nothing is sent | `test_no_active_profile_is_shown_as_such` |
| `answer_sets.py` | `guidance.active_profile()` returns no row: no active set | `test_upgrade_maps_core_only_and_a_deleted_profile_gives_nothing` |
| migration `0016_answer_profiles.sql` | activates a start set on install and for every earlier choice | `test_upgrade_replaces_a_deleted_active_set_and_keeps_names_unique` |

## 12. Public access with Home Assistant sign-in (ADR 081, 084)

Since 0.8.0 (`XOMTRA_AUTH_MODE=ha` is the default; Entra ID stays an option with
`XOMTRA_AUTH_MODE=entra`):

- By default only Home Assistant administrators may connect
  (`XOMTRA_HA_ROLE_MAP=admin=xomtra.Admin,user=`); other HA users need a role on the admin
  page **Users**. Since ADR 126 the map allows only `admin=xomtra.Admin` or `admin=` and an
  empty `user=`; any other value stops the server at start.
- The Claude connector and the admin GUI require two-factor authentication in Home
  Assistant (`XOMTRA_HA_REQUIRE_MFA`, default `true`, ADR 115). xomtra reads it from
  `auth/current_user` at sign-in: it checks that the user has a multi-factor module
  turned on, not that Home Assistant asked for the second factor at this sign-in (the
  trusted networks provider skips it), so do not use trusted networks where xomtra's
  sign-in page is reached. In the add-on (Ingress) xomtra cannot see it (Home
  Assistant's user list does not say), so Home Assistant's own sign-in decides; with
  Entra ID the tenant's conditional access does. Personal MCP tokens are issued only
  in the admin GUI, so the same rule covers who may get one.
- Right after sign-in the connector **revokes the user's Home Assistant token**, like the
  admin GUI does, and keeps its own session (`access.session`, `XOMTRA_SESSION_DAYS`,
  180 days by default; in the last 14 days `server_info` asks the assistant to tell the
  user to connect again). While xomtra does not see HA's user list (see below), a
  session ends 30 days after the sign-in at the latest (ADR 098).
- Claude's access tokens are short (`XOMTRA_ACCESS_TOKEN_MINUTES`, 60 by default). A
  renewal never goes to Home Assistant: xomtra checks the session, the access list and
  the user's state and refuses it once any of them says no (ADR 098).
- Every request is checked against the session and the access list; **Disconnect** on
  the page AI assistants ends a sign-in. Removed or deactivated HA users and changed admin
  rights take effect within minutes when xomtra's own HA connection uses an
  administrator token: the admin GUI (not the MCP server) reads HA's user list every
  5 minutes into `access.ha_user`. With a token without admin rights xomtra cannot see
  them; disconnect such users on the page Users. Then a removed user keeps the connector
  30 days after their sign-in at the most: the list counts while the admin GUI has read
  it within the last day, so it lengthens sessions to `XOMTRA_SESSION_DAYS` again once it
  is back, and shortens them a day after it is gone.

## 13. Signed news (ADR 075)

The admin GUI downloads news and security notices from `news.xomtra.com`; it is on by
default (opt-out, ADR 075 §10) and shows on the overview what it sends. The code that
decides whether such a file is trusted is in `hacore.news`.

- **One request a day, from the admin only.** The admin process downloads
  `https://news.xomtra.com/v1/feed.json` and its signature once a day, at a random time
  drawn anew each UTC day, the first time 1 to 24 hours after the first start. The MCP
  server and the ingest never connect there. The request carries only the version and
  the edition (`addon` or `compose`) in the User-Agent and, at most once a day and only
  when an administrator turned it on, the anonymous count mark `X-Xomtra-Count: 1`; no
  identifier, no cookie, no data of the
  installation. The server sees the source IP address, as with any request. No
  redirect is followed; the whole attempt has a deadline.
- **On by default, a recorded exception.** A missing `XOMTRA_NEWS` means on (opt-out).
  This is a deliberate exception to the rule that a missing setting ends in a refusal,
  decided by the maintainer in ADR 075 v2.1 §10 (confirmed 2026-11-30) so that security
  notices reach installations; it is reviewed before the first paid service and at
  Gate 1.0. The upgrade notes say so, and the overview shows the channel from the first
  sign-in. The exception covers only the download from the publisher: the request
  carries the version and the edition, the server keeps nothing without the count mark,
  and nothing changes without an action of the user (ADR 134).
- **The count is opt-in** (ADR 075 variant B, ADR 134 point 7A). The count mark is
  off in a new installation and after the upgrade with migration 0018 in every
  installation, also one whose card showed it ticked (it was ticked by default, so no
  stored "on" was a choice). Only an administrator ticking it on the card turns it on;
  `XOMTRA_NEWS_COUNT=true` (and the add-on's default option) only allows it.
- **Off in the configuration.** `XOMTRA_NEWS=false` (add-on option `news`) turns the
  channel off: no job runs and nothing is sent. `XOMTRA_NEWS_COUNT=false` (option
  `news_count`) forbids the count mark. `false` in the configuration cannot be
  turned on again in the admin GUI.
- **Off in the admin GUI.** The card News on the overview has the same two switches
  (role Admin). Effective is configuration AND admin: the configuration can only forbid,
  the card turns the count on.
  The job reads them before every attempt; with them unreadable nothing is attempted.
  A change is written to the audit (`admin:news_setting`) before it takes effect.
- **Check now.** An admin can bring today's next attempt forward on the card. It goes
  through the same job and rules (configuration and switches, audit record
  `admin:news_check_now` first, count mark at most once a day); once today's attempts
  are over (a success or the last retry) nothing more is sent, so there are still at
  most 4 requests a day. With `XOMTRA_NEWS=false` there is no job and nothing to check.
- **Nothing is written to Home Assistant.** News are shown only in the admin GUI; a
  notification in Home Assistant is postponed until after the beta (maintainer
  2026-12-01), so xomtra stays read only towards Home Assistant.
- **Shown as escaped text with a fixed subset of formatting.** A news item is escaped
  first; no HTML of the file is ever rendered. Then the code puts fixed tags without
  attributes around pieces of the escaped text: `###`/`####` headings, `-`/`*`/`1.`
  lists, `**bold**`, `` `code` `` and fenced code blocks (ADR 128). There is no italic
  (it would rewrite commands such as `rm *.bak*`) and no `[label](url)`: a link always
  shows its whole address. Image syntax, tables and raw HTML stay visible as text (an
  allowlisted address in them is still a link, never an image). Only an `https`
  address of `xomtra.com`, `github.com/xomtra` or `www.home-assistant.io` with a plain
  path (no `.` or `..` segment, no percent encoding, query, user or port) becomes a
  link, opened in a new tab without referrer; numbered lists always count from 1.
  The Content-Security-Policy of the admin GUI stays the second line of defence.
- **Audit.** The configuration at start and on every change (`admin:news_config`) and
  every attempt (`admin:news_attempt` before it starts, `admin:news_check` with its
  result, which names a rule, never content) are written to the audit; with the audit
  down no attempt is made. The attempt is also stored in the database before the
  request (count mark spent, retry scheduled); when that write fails, nothing is
  downloaded, so restarts cannot repeat requests.

- **Signature before parsing.** A file is read only after its minisign signature
  (Ed25519, prehashed) by one of two public keys pinned in the code, and so in the
  signed image, has been verified, together with its trusted comment. `k1` signs; `k2`
  is kept offline and may only revoke `k1`, for good. The private keys are kept offline
  by the maintainer; CI, GitHub and Cloudflare have none, so a compromise there cannot
  forge news. Pinned keys: `k1` FBA6C10B9D1BA21C, `k2` 016B73492BEE2142, generated by
  the maintainer on 2026-11-30. They replaced the keys pinned in 0.12.0
  (4F3075F354B0C5DF, 3B5D355BD8B3F471), whose private keys were not available; no file
  was ever signed with those, so nothing had to be revoked. The same key files are in
  `keys/` of xomtra/news, and its CI compares them with this code.
- **Strict file.** At most 128 KiB; strict JSON (no duplicate keys, no NaN); fixed fields
  and limits; ASCII patterns; texts without control or invisible characters (bidi marks,
  zero width, private use).
- **No rollback, no freeze.** The sequence number must grow per key; a file expires at
  most 14 days after it was issued; an older or expired file is refused and the last
  valid state is kept.
- **What the server keeps.** The Worker `xomtra-news` (xomtra/news) has logs and
  Logpush off and writes no `console` output. A counted request becomes one data point
  in Workers Analytics Engine with only the version (a version not in its list becomes
  `other`) and the edition; never the IP address, the `cf` object or other headers.
  Analytics Engine keeps it for up to 3 months; a daily cron sums the previous day into
  the D1 table `daily(day, version, edition, count)`, which is kept. The IP address is
  used only in memory for a rate limit (10 requests a minute); above it the file is
  still served, only not counted. User guide: [setup/news.md](setup/news.md).
- **Nothing to the model.** News are shown only in the admin GUI. Only the admin's
  database role reaches the schema `news`; the MCP server's role (`xomtra_audit`), the other roles and
  `public` have no privilege on it (ADR 075 §6, ADR 090; test
  `test_no_role_but_the_admin_reaches_schema_news` in `packages/hacore/tests/test_news_negative_fetch.py`).

## Not decided yet

Optional TLS for the add-on's MCP port (ADR 076).
