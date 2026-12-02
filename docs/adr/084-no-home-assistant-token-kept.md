# ADR 084: Sign-in through Home Assistant without keeping a Home Assistant token

- **Status:** Implemented, 2026-11-27
- **Changes:** ADR 053, ADR 081. **See also:** [docs/security.md](../security.md)

## Context

When the Claude connector signed in through Home Assistant, xomtra kept the user's
Home Assistant access and refresh token. Such a token has no scopes: for an
administrator it controls the whole home and its configuration. A compromise of the one
service exposed to the internet (the MCP server) would have given full control of Home
Assistant and broken "read only by design".

## Decision

1. **Revoke the Home Assistant token right after the identity is checked.** xomtra reads
   the identity, the admin flag and the MFA modules, creates its own session and deletes
   the Home Assistant refresh token. No usable Home Assistant token of the user stays in xomtra.
2. **xomtra's own session** (`access.session`), fixed at `XOMTRA_SESSION_DAYS` (180 days
   by default) from sign-in; the assistant is told 14 days before the end.
3. **Every request is checked** against the session and the access list. Disconnect in
   the admin GUI takes effect within a minute.
4. **The user is checked in Home Assistant** when xomtra's own Home Assistant
   connection has an administrator token (the add-on): a deleted or deactivated user is
   refused. With a token without admin rights, the access list in xomtra is the source
   of truth.
5. **By default only Home Assistant administrators with two-factor authentication.**
6. The service connection that collects the data is a separate token and is not affected.

## Alternatives

- Keep the token: a compromise of MCP would mean control of the home.
- Keep it only to check users on Docker installations: brings part of the risk back.
- Proxy the Home Assistant login page or an own form: rejected in ADR 081.

## Release

Released in 0.8.0 (see [CHANGELOG](../../CHANGELOG.md)); an earlier release kept the
token. Upgrade, and reconnect the connector once.

## Consequences

A compromise of the MCP server gives at most the data xomtra already has, not control of
Home Assistant. The residual risk noted here, an access token as long as the session,
was later closed: access tokens now last 60 minutes by default and are renewed against
xomtra's session only, never against Home Assistant.
