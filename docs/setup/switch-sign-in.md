# Switch the sign-in between Home Assistant and Entra ID

Advanced, Docker Compose only (the Home Assistant add-on always signs in through Home
Assistant). For an installation that already runs and should change who signs in: from
a Home Assistant account to Microsoft Entra ID, or back. The data, the Home Assistant
connection, the settings, the roles and the issued tokens stay in the Docker volumes;
only `XOMTRA_AUTH_MODE` and the three `XOMTRA_ENTRA_*` values in `.env` change, and only
the services `mcp` and `admin` are recreated.

Both directions work in both access modes. With [local access](local-access.md) the
sign-in decides only who gets into the admin GUI; Claude Desktop and Claude Code keep
their personal tokens. With [access from the internet](claude-connector.md) it is also
the sign-in of the Claude connector.

## What happens at the switch

xomtra changes only how **new** sign-ins are checked. What was signed in before does not
end by itself:

| | What happens | What you do |
| --- | --- | --- |
| Admin GUI sessions | Sessions of the previous provider keep working until they expire (`XOMTRA_ADMIN_SESSION_HOURS`, 8 hours by default). After the switch the page **Users** lists only users of the new provider, so you cannot end them there. | Before the switch, **Disconnect everywhere** on **Users** for the other users, then sign out yourself. |
| Personal MCP tokens (local access) | Every token keeps working with the role of the user who issued it (a token from before per-user tokens: its fixed role), also for users who can no longer sign in. With Entra ID xomtra no longer reads the users of Home Assistant, so a user you deactivate there keeps their tokens. | Issue new tokens under your new account on **MCP tokens**, put them into your clients, then revoke the tokens of the previous provider's users (column *user*). |
| Administrators | Entra ID: the first admin signs in through a one-time link (`setup-link`, once, 24 hours). Home Assistant: its administrators are always `xomtra.Admin`, with two-factor authentication. | See the steps below. |
| Roles of other users | Stay stored per provider (`ha:<user id>`, `entra:<tenant id>:<object id>`) and count again after switching back. Users of the new provider appear on **Users** after their first sign-in, without access until an admin gives them a role (Entra ID: unless an app role is assigned to them in the app registration, which counts once at the first sign-in). | Give the roles on **Users**. |
| Claude connector (access from the internet) | Its sign-ins were made with the previous provider and stop working while the other provider is set. They stay stored on the server, though, and work again if you switch back while they are still valid (Home Assistant: up to `XOMTRA_SESSION_DAYS`). | Disconnect the connector in claude.ai and connect it again. Before leaving Home Assistant, **Disconnect everywhere** also for yourself; before leaving Entra ID, set *no access* on **Users** for anyone who should not get the connector back after a return (its Entra sign-ins have no session that **Disconnect everywhere** could end). |
| `.env` copies | Each block keeps a copy `.env.bak-<date>`; a copy made while Entra ID was set holds the client secret. | Delete them once the new sign-in works. |

## Home Assistant → Entra ID

**1.** Register the application in Entra ID for your access mode
([Entra ID app registration](entra-app-registration.md), steps 1 to 6). Keep the
directory (tenant) id, the application (client) id and the secret *Value* at hand.

**2.** While you still sign in with Home Assistant: on **Users** click **Disconnect
everywhere** for the other users with access, then sign out of the admin GUI. With access
from the internet click it for yourself too, as the last one (it signs you out): it also
ends your connector sign-in, which would otherwise work again after a switch back.

**3.** Copy the whole block into a terminal on the server and press Enter. It finds the
installation from its running containers, so it works from any directory (see
[Find the stack directory](docker.md#find-the-stack-directory)). It asks for the two ids
and the secret (the secret is not shown, a pasted Secret ID is refused), keeps a copy of
`.env`, sets the four values and recreates only `mcp` and `admin`; ingest, the databases
and Caddy keep running. At the end it prints the one-time admin link.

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
an Entra account already has `xomtra.Admin` in xomtra (for example from an earlier period
with Entra ID): sign in with it at `https://<host>/admin/`. If that is not your account,
get a link anyway with `docker compose exec admin xomtra-admin setup-link --force` in the
stack directory.

**5.** Check: the admin GUI signs you in with Microsoft, the page **Users** lists your
account as `xomtra.Admin`, and the **Audit log** shows the sign-in with the identity
provider `entra`. If a service does not start, `docker compose logs admin mcp` in the
stack directory names the missing value.

**6.** Tokens (local access): issue new ones on **MCP tokens** under your Entra account,
put them into Claude Desktop and Claude Code, then revoke every token of a Home Assistant
user. Until you do, they keep working with the role their user had, also for people who
are not in your Entra tenant.

**7.** Once Entra ID works, delete the `.env.bak-*` copies the block made: a copy from a
second run holds the secret.

**With access from the internet:** switch to the public mode first, with the Home
Assistant sign-in ([Access from the internet](claude-connector.md)), and check it from
outside; only then switch the sign-in. Do steps 2 and 3 of the registration as well, and keep
`XOMTRA_HA_URL` in `.env` (going back needs it, and ingest reads it when
`XOMTRA_HA_TOKEN` is there too). The admin GUI, and with it the one-time link, stays
reachable only from `ADMIN_CIDR`; the connector signs in with Entra ID from anywhere.
Disconnect the connector in claude.ai and connect it again. Users without a role in
xomtra can connect but may only call `whoami` until an admin gives them a role on
**Users**.

## Entra ID → Home Assistant

You need: Home Assistant connected on the admin page (**Home Assistant › Connection**), a
Home Assistant administrator account with two-factor authentication (unless
`XOMTRA_HA_REQUIRE_MFA=false`), and a browser that reaches Home Assistant at the address
of that connection (or at `XOMTRA_HA_AUTH_URL`, when set). With access from the internet
also the line `XOMTRA_HA_URL=<Home Assistant URL>` in `.env`; the block stops without it.

**1.** While you still sign in with Entra ID: on **Users** click **Disconnect
everywhere** for the other users, then sign out of the admin GUI. With access from the
internet, Entra sign-ins of the connector stay stored and would work again if you ever
switch back to Entra ID: set *no access* on **Users** first for anyone who should not get
the connector back then.

**2.** Copy the whole block into a terminal on the server and press Enter. It finds the
installation, keeps a copy of `.env`, removes `XOMTRA_AUTH_MODE` and every
`XOMTRA_ENTRA_*` line (Home Assistant is the default), recreates only `mcp` and `admin`
and prints where to sign in:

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
touch .env && chmod 600 .env
if grep -q '^XOMTRA_ACCESS_MODE=public' .env && ! grep -Eq '^XOMTRA_HA_URL=.' .env; then
  echo "ERROR: access from the internet needs XOMTRA_HA_URL in .env, see the guide" >&2; exit 1
fi
cp -p .env ".env.bak-$(date +%Y%m%d-%H%M%S)"
sed -i -e '/^XOMTRA_AUTH_MODE=/d' -e '/^XOMTRA_ENTRA_/d' .env
docker compose up -d --wait --no-deps mcp admin \
  || { echo "ERROR: see docker compose logs admin mcp in $PWD" >&2; exit 1; }
docker compose ps --format 'table {{.Service}}\t{{.Image}}\t{{.Status}}'
docker compose exec admin xomtra-admin setup-link
)
```

**3.** Open `https://<host>/admin/` and sign in with the Home Assistant administrator
account; it is `xomtra.Admin` without a link. Check the page **Users** and the sign-in
with the identity provider `ha` in the **Audit log**. Other Home Assistant users have the
role they had before Entra ID, or none until you give one.

**4.** Tokens (local access): issue new ones under your Home Assistant account, put them
into your clients, then revoke every token of an Entra user on **MCP tokens**. The page
**Users** does not list Entra users now, so revoking their tokens is the only way to end
their access.

**5.** With access from the internet: disconnect the connector in claude.ai and connect
it again from a network where your browser reaches Home Assistant (at home or over VPN).

**6.** Once the sign-in works, delete the `.env.bak-*` copies (they hold the client
secret), the client secret in Entra ID and, if you will not come back, the app
registration.

## Going back

Each direction is the rollback of the other: run the block of the other direction. Keep
the app registration and its secret until the new sign-in works; the Entra block asks
for the secret *Value* again, which Entra ID shows only once (otherwise create a new
secret). Do not restore a whole `.env.bak-*`: after an upgrade in between it would bring
back old image pins.

## Problems

- *The sign-in expired or was not started here*: the sign-in took longer than 10 minutes,
  or it started at another address than the one it returned to. Start again from the
  address that `setup-link` prints, the same as in the redirect URI.
- `AADSTS50011` (redirect mismatch): the redirect URI in the app registration must be
  exactly `https://<host>/admin/auth/callback` (with access from the internet also
  `https://<public-host>/auth/callback`).
- `AADSTS50105`: the account is not assigned to the enterprise application.
- *Entra did not issue a token*: the secret is wrong (the Secret ID instead of the Value)
  or expired.
- The Home Assistant sign-in is refused for lack of two-factor authentication: turn it on
  in Home Assistant (**Profile → Security**).
- More in [troubleshooting](troubleshooting.md).
