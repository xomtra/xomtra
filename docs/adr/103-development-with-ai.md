# ADR 103: How xomtra is developed with AI

- **Status:** Accepted, 2026-11-28 (in force; some points are still being introduced)
- **See also:** [docs/development.md](../development.md), [docs/releasing.md](../releasing.md),
  [docs/continuity.md](../continuity.md), ADR 099, 101, 105

## Context

AI writes the code, the tests and the docs; one maintainer decides and merges. Mistakes
are correlated when the same model writes the code and its tests: a security fault passed
several releases and reviews. The pace of releases ran ahead of checking value and safe
upgrades, and a second human approval cannot be required with one account.

## Decision

1. **Definition of done** in the pull request template: ADR status, CHANGELOG, tests
   (negative tests for security), upgrade note on schema changes, security impact,
   docs. One work label: `analyzy`, `gate-beta`, `security`, `infra`.
2. **Independent review:** every pull request is reviewed automatically by another
   session with an adversarial brief, as a comment and a status check, never by the
   session that wrote the code. Pull requests labelled `security` are also reviewed by
   the maintainer against a seven-point checklist (fail-closed, role checked on the
   server, no new secret where it is not needed, no new egress or port, a negative test,
   audit without secrets, CHANGELOG and docs/security.md).
3. **CI, in this order:** an authorization matrix (every admin route and MCP tool × role ×
   missing or forged headers), the upgrade test N-1 → N (ADR 101), a red `main` stops
   merges except the fix, a restore-from-backup test, fuzz and property tests of the SQL guard.
4. **Staging and canary:** every release installed next to a fake Home Assistant; the
   maintainer's installation as the canary on the `beta` channel a day before `stable`;
   a weekly dogfooding report.
5. **Release train once a week** on a fixed day; patches only for security and blocking
   bugs; 24 hours on the canary before `stable`.
6. **Support before the beta:** a diagnostic bundle in the admin GUI, issue and
   discussion templates, an answer within 48 hours in the beta.
7. **Docs:** the README with position, editions and limits; ADRs in `docs/adr/` in
   English, without installation-specific data, around the beta.
8. **Continuity:** a runbook, an offline backup signing key, CONTRIBUTING and good first
   issues at the start of the beta.
9. **Not before Gate 1.0** (only a new ADR changes this): VM appliance, cloud phase,
   further core work, ChatGPT and claude.ai for the add-on, translated admin GUI, new admin
   pages, new security features beyond high findings, new MCP tools before Gate β, new
   editions or distribution channels.
10. **AI work:** small pull requests (under 400 lines without tests); tests for security
    and migrations written from the ADR before the code.

## Alternatives

| Option | Why not |
|---|---|
| Required approval in the ruleset | One account opens and approves; it would only block merges. |
| The maintainer reviews every pull request alone | Not sustainable at this volume; the human review targets `security`. |
| AI review in the session that wrote the code | Correlated mistakes, no independence. |
