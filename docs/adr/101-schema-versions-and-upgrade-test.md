# ADR 101: Schema versions, migrations in one place, upgrade test N-1 → N

- **Status:** Implemented, 2026-11-29
- **See also:** [docs/setup/backup.md](../setup/backup.md), [docs/releasing.md](../releasing.md), ADR 045, ADR 099

## Context

Tables were created by idempotent SQL at every start and extended with
`ADD COLUMN IF NOT EXISTS` in many places. There was no schema version, no order of
migrations, no check that the database is newer than the code and no upgrade test, while
a release had just added users, sessions and the binding to a Home Assistant instance.

## Decision

1. **A schema version** in every database and in the lake: `xomtra_schema(component,
   version, applied_at, app_version)`.
2. **Migrations in one place:** numbered, forward-only migrations in
   `hacore.migrations`, run by `xomtra-migrate` from an init step (Compose) or the init
   service (add-on) before the other services start. The first migration is the existing
   state, so running installations pass it unchanged. Start-up scripts keep only roles,
   databases and passwords.
3. **Safeguards:** migrations hold an advisory lock; a database with a higher version
   than the code knows stops the start with a clear error (no downgrade). Destructive
   changes (drop, change of type) take two steps over two minor releases.
4. **Going back means restoring a backup.** The upgrade note of every release that
   changes a schema says so and recommends a backup first.
5. **Upgrade test in CI:** the images of the previous release run with a fake Home
   Assistant data set, ingest and analyses run, then the images of the pull request take
   over; the test checks that migrations ran, data and findings stayed, and sign-in and
   tokens work. For Compose and the add-on. Required for a release.
6. **Major Postgres upgrades:** a documented plan and a CI test before switching.

## Alternatives

| Option | Why not |
|---|---|
| Keep idempotent SQL at start-up | Misses renames, type changes and order; nothing to test an upgrade with. |
| Alembic for Postgres, something else for the lake | Two migration tools, and a SQLAlchemy model the project does not otherwise use. |
| Each service migrates at its own start | Races on parallel start, unclear order. |
| Support downgrades | Costly and rarely used; restoring a backup is simpler and testable. |
