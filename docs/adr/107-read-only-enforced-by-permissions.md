# ADR 107: Read only enforced by permissions

- **Status:** Implemented, 2026-11-30
- **See also:** ADR 102 ("read only by design"), [docs/security.md](../security.md)

## Context

"Read only" was guaranteed only by the code never sending a write command. The Home
Assistant client could send anything; the MCP server, the service exposed to clients,
had the same lake credentials as ingest; and services shared one user id and could read
each other's secrets. A remote code execution in the MCP server could have meant control
of the home.

## Decision

1. **Allowlist of Home Assistant commands in the client.** The client refuses, before
   sending, every WebSocket command outside a fixed list of read commands (plus the
   deletion of the session it created at sign-in, ADR 084). A contract test finds every
   command in the code and checks it is on the list. Extending the list is a
   pull request labelled `security`.
2. **MCP reads the lake with read-only credentials:** a Postgres role with `SELECT` on
   the lake catalog only and a storage identity that may only read; in the add-on, a
   user id without write access to the lake.
3. **Add-on: processes separated.** The MCP server runs under its own user id, without
   the Supervisor token, the Home Assistant token, the database superuser password or
   the keys of the admin GUI; each service gets only its own environment.
4. **Test code out of the runtime packages**, enforced by an import contract.
5. **Compose: each secret only for its own service:** each service under its own user
   id, each secret file owned by its service with mode 0400.

Each point needed a targeted test of its assumption before it was closed, an upgrade note
with a rollback where ownership changed, and an upgrade test N-1 → N. A failed
assumption means a change of this ADR, never a silent workaround in a pull request. The
docs state exactly what is isolated (user ids, environment, file permissions) and what
is shared (container, kernel, network namespace).

## Release

Released in 0.13.0 (see [CHANGELOG](../../CHANGELOG.md)). Installations on an earlier
release do not have these protections; upgrade.

## Alternatives

- Keep the convention and only sharpen the docs: "read only by design" would stay a promise.
- A separate proxy in front of Home Assistant passing only read commands: stronger, but a
  new component and memory on small hosts. Possible after 1.0.
- The allowlist alone: protects against a bug in xomtra, not against a compromised MCP server.
- Separate volumes per service: changes the volume layout and the backups; own user ids are smaller.
