# ADR 081: Home Assistant sign-in first, Microsoft Entra ID optional

- **Status:** Implemented, 2026-11-27
- **Builds on:** ADR 053 (sign-in with the Home Assistant account). **See also:** ADR 084,
  ADR 097, [docs/setup/ha-login.md](../setup/ha-login.md),
  [docs/security.md](../security.md)

## Decision

1. **The Home Assistant account is the default and recommended sign-in** in every
   edition and mode (`XOMTRA_AUTH_MODE=ha`).
2. **Microsoft Entra ID stays as an option** (`XOMTRA_AUTH_MODE=entra`) for conditional
   access, enforced MFA or central account management. The docs call it an advanced option.
3. One provider per installation.

| Edition, mode | Admin GUI | AI clients |
|---|---|---|
| Home Assistant add-on | Home Assistant Ingress | personal tokens in the LAN |
| Docker Compose, local | Home Assistant account or Entra ID | personal tokens in the LAN |
| Docker Compose, public | Home Assistant account or Entra ID | claude.ai through the OAuth proxy (Home Assistant or Entra ID provider) |

4. **Access in public mode:** by default only administrators of Home Assistant may sign
   in. Any other Home Assistant user is refused until an Admin of xomtra adds them in the
   admin GUI with a role (fail-closed). Identity is the Home Assistant user id, never the name.
   **Two-factor authentication in Home Assistant is required** by default.
5. Removal in Home Assistant or in the access list takes effect within minutes.

## Reason

The main goal is adoption. Every user of xomtra already has a Home Assistant account;
a tenant, an app registration, secrets and app roles are a barrier for a household.
Keeping Entra ID costs little and serves organisations.

## Alternatives

| Option | Why not |
|---|---|
| Entra ID as the default | A barrier for households, against the goal of adoption. |
| Home Assistant only | Entra ID is ready, cheap to keep, and needed for conditional access. |
| More providers (Google, GitHub, generic OIDC) | Anyone with such an account could sign in, so xomtra would need its own allowlist; every user has a Home Assistant account anyway. |
| Both providers in one installation | The OAuth library does not support it; security-sensitive custom code. Deferred until there is demand. |
| An external broker (Authentik, Keycloak) | Another service for a household. |
| A proxy or own form for the Home Assistant login | Would handle the user's Home Assistant password. |

## Later changes

ADR 084 removed the user's Home Assistant token after sign-in. Roles are kept in
xomtra's database since ADR 097.
