# ADR 097: What the Reader role does not see; users and roles in xomtra

- **Status:** Implemented, 2026-11-28
- **Changes:** ADR 038 (policy by role). **See also:** ADR 081, ADR 084,
  [docs/security.md](../security.md), [docs/setup/admin-gui.md](../setup/admin-gui.md)

## Context

The rights of the roles came from one fixed policy file. A user who wanted the Reader to
see one more sensor had no way to change it in the admin GUI and tended to hand the AI
client a long-lived Admin token instead.

## Decision

### A. The Reader's part of the policy is set in the admin GUI

1. A page **What Reader cannot see**: domains with entity counts (new domains are
   visible, the list is a denylist), the location patterns, exceptions for single
   entities in both directions, `states.attributes`, the views the Reader may read and
   the row limit. "Restore defaults" returns to the policy file.
2. Changes are stored append-only, keyed by role; every change is audited. The MCP
   server reads the setting through one security-definer function.
3. The MCP server refreshes the setting at most every 30 seconds and keeps the last value
   when the database is down; **until the first successful read after start it is
   fail-closed** (Reader gets only `whoami`). Hiding happens in temporary DuckDB views,
   so it covers every tool including `query_sql`.
4. Fixed: the tools of both roles and the whole Admin role. No custom roles (ADR 109
   rejected them later).

### B. Users and roles live in xomtra

1. **xomtra defines and assigns roles.** Home Assistant and Entra ID only prove the identity.
2. A user is a stable id (Home Assistant user id, or Entra tenant and object id), never
   an e-mail address. A new identity has no role until an Admin assigns one.
3. First Admin: Home Assistant administrators are Admin; with Entra ID the person who
   signs in through a one-time setup link.
4. **A token has the role of the user who created it,** evaluated on every call: a lower
   role applies within 30 seconds, removing or deactivating the user voids the tokens.
   Existing tokens kept their role as a ceiling.
5. Users see and revoke their own tokens; an Admin sees and revokes all.
6. **Admin GUI:** an Admin may do everything; any other role may only manage its own
   tokens. Enforced on the server for every route, **deny by default**: a route that
   does not name its roles is Admin only. Refusals are audited.

## Alternatives

- Admin as the default role of a token: a token is a long-lived key in the client;
  least privilege wins.
- Only a custom policy file: the add-on has none, the admin GUI cannot show it, and
  changes are not audited.
- The whole policy in the database, including Admin and custom roles: tokens, the
  Home Assistant mapping and Entra app roles depend on the role names, and an Admin
  could widen their own access.
- An allowlist of domains for the Reader: new domains would vanish without explanation.
