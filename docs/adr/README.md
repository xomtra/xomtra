# Architecture decisions

xomtra records its decisions as numbered ADRs (architecture decision records). The
full records live in the maintainer's project records; this page is their public index.
Selected key decisions are published here in full, in English; their numbers in the
table link to them. Every ADR states the decision, the alternatives and the reason; the
[development rules](../development.md) and the pull request template cite them by number.
A published text may cite an ADR that is only in the index below.

- One series of numbers for all repositories of the project. A rejected, superseded or
  deferred number stays in the list and is never reused.
- Numbers below 021 are not tracked. 082, 083, 085 and 088 were working numbers of a
  review and never became ADRs; 086 and 087 were working numbers replaced by 100 and 101.
- Left out until they are public: decisions about the maintainer's own records (the
  backlog of ideas and debt, the choice of models for work sessions) and about security
  findings that are still being worked on. Decisions about how the project works (gates,
  cadence, the development methodology) are listed. 110 is reserved; 112, 116, 119 and
  122 are left out by this rule. Proposed, deferred and rejected decisions are listed.
- Status: **Implemented**, **Accepted** (decided, the work is open or the decision is a
  rule), **Proposed**, **Deferred**, **Superseded**, **Rejected**. The date is the date of
  the status; a dash means it was not recorded.

| ADR | Decision | Status | Date |
|---|---|---|---|
| 021 | The repositories are public from the start; nothing specific to one installation goes into them | Accepted | – |
| 022 | Licence Apache 2.0 (confirmed by 102) | Accepted | – |
| 023 | Monorepo as a uv workspace, Python 3.13 | Implemented | 2026-11-22 |
| 024 | Images signed with cosign (keyless) and with build provenance | Implemented | 2026-11-22 |
| 025 | DuckDB extensions baked into the image; data inlining off | Implemented | 2026-11-22 |
| 026 | Hardened OAuth proxy (FastMCP AzureProvider) | Implemented | 2026-11-22 |
| 027 | Trivy as a pinned container | Implemented | 2026-11-22 |
| 028 | Public access through a port forward and Caddy instead of a tunnel service | Implemented | 2026-11-22 |
| 029 | Containers without file capabilities; network requirements of the VM | Implemented | 2026-11-22 |
| 030 | Bronze layer append-only, idempotent by key | Implemented | 2026-11-23 |
| 031 | SQLMesh over DuckLake on DuckDB 2, state in Postgres | Implemented | 2026-11-23 |
| 032 | Dagster for orchestration; the live stream as a service of its own | Implemented | 2026-11-23 |
| 033 | Data only from the running Home Assistant instance, no import from backups | Implemented | 2026-11-23 |
| 034 | Separate retention for states and statistics; deletion by DuckLake maintenance | Implemented | 2026-11-23 |
| 035 | Contract tests against Home Assistant in a container, with a non-admin token | Implemented | 2026-11-23 |
| 036 | Idempotent Postgres initialisation and roles of the service databases | Implemented | 2026-11-23 |
| 037 | Entity catalog with a daily profile and drift | Implemented | 2026-11-23 |
| 038 | Policy layer by role (Reader without `states.attributes`) | Implemented; merging of several roles replaced by one role per access (126, 127; #379) | 2026-11-23 |
| 039 | `query_sql`: SQL guard and a locked-down DuckDB | Implemented | 2026-11-23 |
| 040 | Audit of MCP calls in Postgres, insert-only, fail-closed, 90 days | Implemented | 2026-11-23 |
| 041 | Admin GUI and Dagster UI only from the admin network and with the Admin role | Implemented | 2026-11-23 |
| [042](042-correlations.md) | Correlations: hourly grid, residuals, lag 0–24 h, false discovery rate | Implemented | 2026-11-23 |
| 043 | Outdoor temperature from the Open-Meteo archive | Implemented | 2026-11-23 |
| 044 | Entities excluded from ingest and analysis by Home Assistant labels | Implemented | 2026-11-23 |
| 045 | Release management: SemVer tags, the release promotes the images built by CI on `main` | Implemented | 2026-11-24 |
| 046 | Anomalies and change points of single entities | Implemented | 2026-11-24 |
| 047 | MCP tool `get_findings`, hidden entities filtered out | Implemented | 2026-11-24 |
| 048 | Weekly summary of findings | Implemented | 2026-11-24 |
| 049 | Appliance distribution: add-on and a small hardware box | Deferred | – |
| 050 | Light edition: local file system instead of SeaweedFS, a worker instead of Dagster (the add-on) | Implemented | 2026-11-25 |
| 051 | Operating system and updates of an appliance | Deferred | – |
| 052 | Remote access through a relay with SNI passthrough | Deferred | – |
| 053 | Sign-in with the Home Assistant account | Implemented | 2026-11-25 |
| 054 | VM appliance images for Proxmox and VMware | Deferred | – |
| 055 | Distribution strategy: adoption before monetisation | Accepted | 2026-11-24 |
| 056 | Local mode without a public endpoint | Implemented | 2026-11-25 |
| 057 | Product name xomtra, public repository in the `xomtra` organisation | Accepted | 2026-11-24 |
| 058 | Configurable exclusion labels | Implemented | 2026-11-24 |
| 059 | Local access: personal tokens, a local CA, the Desktop Extension | Implemented | 2026-11-25 |
| 060 | Analysis settings (narrowed by 113) | Implemented | 2026-11-25 |
| 061 | Internal keys generated at installation | Implemented | 2026-11-25 |
| 062 | Analysis methodology v2 | Implemented | 2026-11-25 |
| 063 | Postgres inside the add-on (catalog, audit, tokens) | Implemented | 2026-11-25 |
| 064 | Relations within one Home Assistant area | Implemented | 2026-11-25 |
| 065 | Recommendations of the reviewers of the methodology paper | Implemented | 2026-11-25 |
| 066 | Lower bound of the anomaly scale from the tail of the series | Implemented | 2026-11-25 |
| 067 | Low statistical power is reported, not made stricter | Implemented | 2026-11-25 |
| 068 | Usefulness: R₀ ranking and a rulebook of actionability | Implemented | 2026-11-25 |
| 069 | Primary metric NDCG@10 from an AI rating, human check of the top | Implemented | 2026-11-25 |
| 070 | Admin GUI of the add-on through Home Assistant Ingress | Implemented | 2026-11-25 |
| 071 | Rename to xomtra everywhere, without fallback names | Implemented | 2026-11-26 |
| 072 | Pause collection when the disk is full; a free-disk card | Proposed | 2026-11-26 |
| 073 | Default guardrails in the MCP instructions | Superseded by 080 and 090 | 2026-11-28 |
| [074](074-contributor-licence-agreement.md) | Contributor licence agreement through cla-assistant.io | Implemented | 2026-11-26 |
| 075 | Signed news channel: signed Markdown, opt-out, a daily count of subscribers without ids | Accepted | 2026-11-29 |
| 076 | Optional TLS for MCP in the add-on | Proposed | 2026-11-26 |
| 077 | Compose initialises itself (`docker compose up` only) | Implemented | 2026-11-26 |
| 078 | Analysis window sized by memory; retention unchanged | Accepted | 2026-11-29 |
| 079 | Conditions on the analyses for Gate β and Gate 1.0 | Accepted | 2026-11-30 |
| 080 | Guardrails also outside the MCP instructions | Implemented | 2026-11-26 |
| [081](081-sign-in-home-assistant-first.md) | Home Assistant sign-in first, Microsoft Entra ID optional | Implemented | 2026-11-27 |
| [084](084-no-home-assistant-token-kept.md) | Sign-in through Home Assistant without keeping a Home Assistant token | Implemented | 2026-11-27 |
| 086 | Working number (light Docker edition) | Superseded by 100 | 2026-11-28 |
| 087 | Working number (schema migrations) | Superseded by 101 | 2026-11-28 |
| 089 | Target architecture: a core and data plugins (only the first step started) | Accepted | 2026-11-27 |
| 090 | Guardrails as local named sets in the admin GUI | Implemented; core rules and factory sets in the code replaced by 131 | 2026-11-27 |
| 091 | Forecasts of consumption and trends | Proposed | 2026-11-27 |
| 092 | Non-commercial licence | Rejected by 102 | 2026-11-28 |
| 093 | Moving data to a new installation (export and import, after 1.0) | Accepted | 2026-11-29 |
| 094 | Retention periods set in the admin GUI | Implemented | 2026-11-28 |
| 095 | Docker Compose only for the standard edition; the light edition only as the add-on | Implemented | 2026-11-28 |
| 096 | Data bound to one Home Assistant instance | Implemented | 2026-11-28 |
| [097](097-roles-and-reader.md) | What the Reader role does not see; users and roles in xomtra | Implemented | 2026-11-28 |
| 098 | Hardening of authentication ([docs/security.md](../security.md)) | Accepted | 2026-12-02 |
| [099](099-gate-beta-and-gate-1-0.md) | Gate β and Gate 1.0 instead of one gate; work in progress and cadence | Accepted | 2026-11-28 |
| 100 | Light Docker edition (after the beta starts) | Accepted | 2026-11-28 |
| [101](101-schema-versions-and-upgrade-test.md) | Schema versions, migrations in one place, upgrade test N-1 → N | Implemented | 2026-11-29 |
| [102](102-position-and-licence.md) | Position "long memory and analyst next to ha-mcp"; Apache 2.0 for good | Accepted | 2026-11-28 |
| [103](103-development-with-ai.md) | How xomtra is developed with AI: definition of done, review, CI, cadence, what we will not do | Accepted | 2026-11-28 |
| 104 | Adoption of the development methodology 1.1 | Implemented | 2026-12-02 |
| 105 | Methodology 1.2: pull requests from a bot account, AI review, CHANGELOG fragments | Implemented | 2026-11-29 |
| 106 | No required commit signatures on pull requests to `main` | Implemented | 2026-11-29 |
| [107](107-read-only-enforced-by-permissions.md) | Read only enforced by permissions | Implemented | 2026-11-30 |
| 108 | Effective time zone: admin setting, `XOMTRA_TIMEZONE`, Home Assistant, OS, UTC | Implemented | 2026-12-02 |
| 109 | Named custom MCP roles | Superseded by 127 | 2026-12-07 |
| 111 | Documentation chatbot on the website (implementation deferred) | Accepted | 2026-11-30 |
| 113 | The admin GUI holds only operational parameters of the analyses | Implemented | 2026-11-30 |
| 114 | Diagnostic bundle and log collection for support | Accepted | 2026-11-30 |
| 115 | Two-factor authentication also for the admin GUI sign-in with Home Assistant | Accepted | 2026-11-30 |
| 117 | Anomaly baseline level from the last 14 days | Implemented | 2026-12-01 |
| 118 | An anomaly after a change point is reported as the change point | Implemented | 2026-12-01 |
| 120 | Adoption of the development methodology 1.3 | Accepted | 2026-12-01 |
| 121 | Adoption of the development methodology 1.4: review rounds, kept findings | Implemented | 2026-12-01 |
| 123 | The development methodology is pinned to a released version | Accepted | 2026-12-02 |
| 124 | Adoption of [MOST](https://github.com/xomtra/most) 1.5.0 | Accepted | 2026-12-02 |
| 125 | Compose: a memory fault must not swamp the host (no swap above a container cap, budget and DuckDB limit bounded by the cap, at least 8 GB RAM; amends gate point 3 of 099) | Implemented; reserves measured for gate point 3 (#276) | 2026-12-04 |
| 126 | One access model: one effective role for every way in, the Home Assistant data account never an admin, Entra ID only authenticates, a public MCP endpoint for OAuth clients of allowed platforms, personal tokens also from the internet, `XOMTRA_PUBLIC_REACH` | Accepted | 2026-12-07 |
| 127 | Custom roles: xomtra.Admin creates, assigns and deletes them (only when unused) | Accepted | 2026-12-07 |
| 131 | Answer guidelines only in editable sets, no rules fixed in the code: the start sets are data, every data result carries the active set, fail-closed when it cannot be read; amends 080 and 090 | Accepted | 2026-12-11 |
| 133 | A section "Voice answers" in the start profiles: spoken answers short, without tables or ids; added by a migration as an editable version, nothing about voice in the code; builds on 131. The migration tells a profile from before the upgrade by the start of its own connection | Implemented (#325) | 2026-12-12 |
| 135 | AI assistants and the admin GUI warn when the data are out of date: how old the processed states and statistics, the analysis, the catalog and the weekly summary are, each read only through the role's own views; a top-level `data_freshness` in MCP results, the rule to mention it in the start profiles | Implemented (#389, #403) | 2026-12-23 |
| 138 | Evaluation of the answers of a language model over the MCP tools: verified questions, branches as roles on the server, thresholds and rules of repetition registered before the first run ([criteria](../evaluation/llm-answers.md)) | Accepted | 2026-12-23 |
| 143 | The AI review runs before the approval, once per commit, with two independent readers for strict pull requests; no second review after the approval except for changes to `.github/` | Accepted | 2026-12-22 |
| 161 | The Dagster UI has no published port: it is reachable only through Caddy behind the sign-in of the admin GUI, and shares internal networks only with Caddy, the admin GUI and Postgres; without Caddy the `dagster` command | Implemented | 2026-12-23 |
| 162 | `query_sql` may use only functions, aggregates, tables and node types on a fixed allow-list, read from DuckDB's own serializer on an empty connection and pinned to the DuckDB version by a fingerprint of the signatures; a second, fail-closed layer over the deny-list of 039, so a function the list does not name is refused even after a DuckDB upgrade; amends 039 | Accepted | 2026-12-28 |
| 166 | The spike with a backup server and a CMDB is measured on synthetic data; real data are a condition of the first release with these sources, and the contract of a real server is checked before the core changes; amends 138 ([criteria](../evaluation/llm-answers.md)) | Accepted | 2026-12-24 |
| 167 | The limit of a workspace at the provider holds the price of the paid evaluation, without a ledger of our own; amends 166 | Accepted | 2026-12-24 |
