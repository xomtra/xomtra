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
runs is switched with the block in
[Switch an existing installation to Entra ID](#switch-an-existing-installation-to-entra-id).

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

For an installation that signs in with Home Assistant now. The data, the Home Assistant
connection, the settings and the issued tokens stay (they are in the Docker volumes).

**1.** Register the application (steps above, for your access mode) and keep the
directory (tenant) id, the application (client) id and the secret value at hand.

**2.** Sign out of the admin GUI, and ask the other admins to sign out too: a session
that is still open keeps working until it expires (`XOMTRA_ADMIN_SESSION_HOURS`, 8 hours
by default), and in Entra mode the page **Users** no longer lists Home Assistant users.

**3.** Copy the whole block into a terminal on the server and press Enter. It finds the
installation from its running containers, so it works from any directory (see
[Find the stack directory](docker.md#find-the-stack-directory)). It asks for the two ids
and the secret (the secret is not shown), keeps a copy of `.env`, sets the four values
and recreates only the services `mcp` and `admin`, the only ones that read them; ingest,
the databases and Caddy keep running. At the end it prints the one-time admin link.

```bash
(
set -eu
D=$(docker ps --filter label=com.docker.compose.project=xomtra \
  --format '{{.Label "com.docker.compose.project.working_dir"}}' | sort -u)
case "$D" in *"
"*) echo "Running containers of xomtra come from more than one directory:" >&2; echo "$D" >&2; exit 1;; esac
case "$D" in */xomtra/deploy/compose) ;; *) echo "No xomtra installation found" >&2; exit 1;; esac
cd "$D"
echo "xomtra in $PWD"
GUID='[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
printf 'Directory (tenant) id: ' > /dev/tty
IFS= read -r TID < /dev/tty
printf 'Application (client) id: ' > /dev/tty
IFS= read -r CID < /dev/tty
for v in "$TID" "$CID"; do
  case "$v" in *[!0-9a-fA-F-]*) v= ;; esac
  printf '%s\n' "$v" | grep -Eqx "$GUID" || { echo "ERROR: that is not an id from Entra" >&2; exit 1; }
done
trap 'stty echo < /dev/tty' EXIT
trap 'exit 130' INT TERM HUP
printf 'Client secret value (input hidden): ' > /dev/tty
stty -echo < /dev/tty
IFS= read -r S < /dev/tty
stty echo < /dev/tty
echo > /dev/tty
case "$S" in ""|*[!A-Za-z0-9._~-]*) echo "ERROR: that is not a client secret value" >&2; exit 1;; esac
if printf '%s\n' "$S" | grep -Eqx "$GUID"; then
  echo "ERROR: that is the secret ID; paste the secret Value" >&2; exit 1
fi
touch .env && chmod 600 .env
cp -p .env ".env.bak-$(date +%Y%m%d-%H%M%S)"
sed -i -e '/^XOMTRA_AUTH_MODE=/d' -e '/^XOMTRA_ENTRA_TENANT_ID=/d' \
  -e '/^XOMTRA_ENTRA_CLIENT_ID=/d' -e '/^XOMTRA_ENTRA_CLIENT_SECRET=/d' .env
[ -z "$(tail -c 1 .env)" ] || echo >> .env
printf '%s\n' XOMTRA_AUTH_MODE=entra "XOMTRA_ENTRA_TENANT_ID=$TID" \
  "XOMTRA_ENTRA_CLIENT_ID=$CID" "XOMTRA_ENTRA_CLIENT_SECRET=$S" >> .env
docker compose up -d --wait --no-deps mcp admin \
  || { echo "ERROR: see docker compose logs admin in $PWD" >&2; exit 1; }
docker compose ps --format 'table {{.Service}}\t{{.Image}}\t{{.Status}}'
docker compose exec admin xomtra-admin setup-link
)
```

**4.** Open the printed link and sign in with the Entra account that should manage
xomtra; it becomes `xomtra.Admin`. The block prints *xomtra is set up* instead only when
an Entra account already has `xomtra.Admin` in xomtra (for example from an earlier
installation with Entra ID whose data you restored): sign in with it at
`https://<host>/admin/`. If that is not your account, get a link anyway with
`docker compose exec admin xomtra-admin setup-link --force` in the stack directory.

**5.** Check: the admin GUI signs you in with Microsoft, the page **Users** lists your
account as `xomtra.Admin`, and the **Audit log** shows the sign-in with the identity
provider `entra`. If the admin GUI does not start, `docker compose logs admin` in the
stack directory names the missing value.

**6.** Revoke the old personal tokens. Tokens issued before the switch keep working
with the role their Home Assistant user had until you revoke them, also for people who
are not in your Entra tenant. Issue new ones on **MCP tokens** under your Entra account,
put them into Claude Desktop and Claude Code, then revoke there every token
of a Home Assistant user (column *user*).

With access from the internet the same block applies; do steps 2 and 3 of the
registration as well. Switch to the public mode first, with the Home Assistant sign-in
([Access from the internet](claude-connector.md)), and check it from outside; then run the
block. Until then keep `XOMTRA_HA_URL` in `.env`: with `XOMTRA_AUTH_MODE=ha` the MCP
server does not start without it in the public mode. Leave it there after the switch
too: going back to Home Assistant needs it again, and ingest reads it when
`XOMTRA_HA_TOKEN` is in `.env` as well. The admin GUI, and with it the one-time link, stays reachable only from
`ADMIN_CIDR`, so open the link from a computer in that network; the Claude connector signs
in with Entra ID from anywhere. If it was connected before, disconnect it in claude.ai and
connect it again. Step 6 applies only if you switch back to local clients later: in the
public mode the page **MCP tokens** issues none.

Once Entra ID works, delete the `.env.bak-*` copies the block made: a copy from a second
run holds the secret.

**Back to Home Assistant:** in the stack directory remove the four values and recreate
the two services (restoring a whole `.env.bak-*` would also bring back old image pins
after an upgrade in between):

```sh
sed -i -e '/^XOMTRA_AUTH_MODE=/d' -e '/^XOMTRA_ENTRA_/d' .env
docker compose up -d --no-deps mcp admin
```

With access from the internet `XOMTRA_HA_URL` must still be in `.env` (see above).
