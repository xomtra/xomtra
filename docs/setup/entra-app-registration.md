# Entra ID app registration

With access from the internet, xomtra uses FastMCP's OAuth proxy (`AzureProvider`): Claude talks OAuth 2.1 + dynamic
client registration to xomtra, xomtra signs the user in at Entra ID with one fixed app
registration. (Connecting claude.ai directly to Entra does not work today because Entra
does not support dynamic client registration, tracked as claude.ai MCP issue #506.)

You need: an Entra tenant where you can register applications and grant admin consent.

## Local access or access from the internet

Entra ID works in both access modes, but it signs in to different things:

| | Local access (`XOMTRA_ACCESS_MODE=local`, default) | Access from the internet (`public`) |
| --- | --- | --- |
| Entra signs in to | the admin GUI only; MCP clients keep using personal tokens | the admin GUI and the Claude connector |
| Redirect URIs (Web) | `https://<local-host>/admin/auth/callback` | `https://<public-host>/auth/callback` and `https://<public-host>/admin/auth/callback` |
| Steps below | 1, 4 (without `mcp.access`), 5, 6, 7 | all |
| `.env` (Docker) | `XOMTRA_AUTH_MODE` and `XOMTRA_ENTRA_TENANT_ID`, `_CLIENT_ID`, `_CLIENT_SECRET` | the same four |

`<local-host>` is the address the admin GUI runs under, `XOMTRA_LOCAL_HOST` (e.g.
`xomtra.home.arpa` or `192.168.1.20`) or the detected LAN address when that is empty;
`docker compose exec admin xomtra-admin setup-link` prints it (*Sign in to the admin GUI
at https://…/admin/*). Register exactly that and open the admin GUI under it. The redirect
works in the LAN: the browser follows it, Entra never connects to your server. The server
itself needs outbound HTTPS to `login.microsoftonline.com`. An installation that already
runs is switched, and back, with the blocks in
[Switch the sign-in](switch-sign-in.md).

## 1. Register the application

Entra admin center → **Identity → Applications → App registrations → New registration**

| Field | Value |
| --- | --- |
| Name | `xomtra MCP` |
| Supported account types | **Accounts in this organizational directory only** (single tenant) |
| Redirect URI | platform **Web**, see the [table above](#local-access-or-access-from-the-internet) |

Note **Application (client) ID** and **Directory (tenant) ID** from the Overview page
→ `.env`: `XOMTRA_ENTRA_CLIENT_ID`, `XOMTRA_ENTRA_TENANT_ID`.

Add the second Web redirect URI of the public mode under **Authentication → Web →
Add URI**. For local tests you can add `http://localhost:8000/auth/callback`.

## 2. Use v2 access tokens (access from the internet only)

**Manifest** → set `"requestedAccessTokenVersion": 2` (in the `api` section of the new
manifest format, `accessTokenAcceptedVersion` in the old one) → Save.
FastMCP validates the v2 issuer `https://login.microsoftonline.com/<tenant-id>/v2.0`.

## 3. Expose an API scope (access from the internet only)

**Expose an API** → Application ID URI → **Add** → keep `api://<client-id>` → Save.
**Add a scope**:

| Field | Value |
| --- | --- |
| Scope name | `mcp.access` (must match `XOMTRA_ENTRA_REQUIRED_SCOPES`) |
| Who can consent | Admins only |
| Admin consent display name | `Access xomtra MCP` |
| State | Enabled |

## 4. API permissions

**API permissions** → Microsoft Graph, delegated: `openid`, `profile`, `email`,
`offline_access` (keep `User.Read`). With access from the internet also add your own
API → `mcp.access`. Then **Grant admin consent for <tenant>**.

## 5. Client secret

**Certificates & secrets → New client secret**, expiry max. 12 months (put a renewal
reminder in your calendar). Copy the *Value* → `.env`: `XOMTRA_ENTRA_CLIENT_SECRET`.
`chmod 600 .env`. Never paste the secret into chats, issues or commits.

## 6. Who may sign in, and the first admin

Entra ID only says **who** someone is; the **role** is xomtra's own (ADR 097 B). App
roles in Entra are not needed.

**Enterprise applications → xomtra MCP → Properties → Assignment required? = Yes**
(only assigned users can sign in), then **Users and groups → Add user/group** and add the
people who may use xomtra.

The first admin of xomtra signs in through a one-time link from the server:

```sh
docker compose exec admin xomtra-admin setup-link
```

It prints `https://<host>/admin/login?bootstrap=<code>`, valid once for 24 hours.
Whoever signs in through it becomes `xomtra.Admin`. That admin then gives everyone else
their role on the admin page **Users**: users appear there after their first sign-in
and have no access until then (only `whoami`). After the last admin left, issue a new
link with `xomtra-admin setup-link --force`. A user is recognised by tenant id and object
id (`entra:<tid>:<oid>`), never by e-mail.

Entra ID only says who a user is: app roles and groups give no role in xomtra (ADR 126).
Roles already given in xomtra stay after an upgrade; a user without one gets it on the
page Users. The last active `xomtra.Admin` cannot lose the role there; give another
user the role first. The `whoami` tool shows the role xomtra gives. What each role may do is described in
[Catalog and MCP data tools](mcp-tools.md).

## The Claude connector with Entra ID

With access from the internet the Claude connector signs in with Entra ID, and xomtra
gives it the role your user has on **Users**; a change there applies within 30 seconds
(`EntraRoles` in `xomtra_mcp/access.py` caches it that long).
The connector model of ADR 126 is so far implemented only for the Home Assistant
sign-in; with Entra ID it **is not there yet** (RM-043, a later release):

| | Home Assistant sign-in | Entra ID sign-in (this release) |
| --- | --- | --- |
| A new connector | pending, confirmed with a six-digit pairing code on **MCP tokens** | the user's role right away, no pairing code |
| Allowed platforms (**MCP tokens → Allowed platforms**) | checked at the confirmation | not used; the callback must be one of Claude's (`XOMTRA_ALLOWED_CLIENT_REDIRECT_URIS`) |
| Connector sign-ins on **MCP tokens**, **Disconnect** | listed, can be disconnected | not listed; **Disconnect everywhere** on **Users** does not end them |
| Who reaches `/mcp` | Claude's IP ranges (`CLAUDE_IP_RANGES`) | the same |

To take the connector away from someone with Entra ID, set *no access* on **Users**:
within 30 seconds the connector may only call `whoami`. Removing the user from the app
in Entra (**Users and groups**) stops their new sign-ins.

ADR 126 also replaces `XOMTRA_ACCESS_MODE` and Claude's IP ranges with
`XOMTRA_PUBLIC_REACH` (`none`, `direct`, `tunnel`) and opens the connector to other
platforms; until that release this guide and [access from the internet](claude-connector.md)
describe `XOMTRA_ACCESS_MODE`. The public opening with Entra ID follows only together
with its pending connector.

## 7. Recommended hardening

- Conditional Access policy for the app: MFA, compliant/known devices or named locations.
- Sign-in logs of the enterprise app are the second audit trail next to xomtra's audit.

## `.env` summary

The Docker installation needs these four lines in either access mode:

```dotenv
XOMTRA_AUTH_MODE=entra
XOMTRA_ENTRA_TENANT_ID=<tenant-id>
XOMTRA_ENTRA_CLIENT_ID=<client-id>
XOMTRA_ENTRA_CLIENT_SECRET=<secret value>
```

Do not add `XOMTRA_BASE_URL` or `XOMTRA_JWT_SIGNING_KEY`: the installation derives the
address from `XOMTRA_LOCAL_HOST` or `XOMTRA_PUBLIC_HOST` and generates the signing key
itself, and a wrong `XOMTRA_BASE_URL` breaks the redirect. `XOMTRA_ENTRA_REQUIRED_SCOPES`
defaults to `mcp.access` (step 3). If your `.env` still has `XOMTRA_BASE_URL` from an
earlier version of this guide, remove it unless it is exactly `https://<host>` of your
access mode; a `XOMTRA_JWT_SIGNING_KEY` there is harmless (the stored key wins). These
notes are for the Docker installation; the Home Assistant add-on has no Entra ID sign-in.

## Switch an existing installation to Entra ID

An installation that signs in with Home Assistant now, and the way back, is switched with
the blocks in [Switch the sign-in between Home Assistant and Entra ID](switch-sign-in.md).
It also says what happens to open sessions, personal tokens, admins and the Claude
connector.
