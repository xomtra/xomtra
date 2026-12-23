# Access from the internet (Grok, Claude and other connectors, OAuth)

**Advanced, optional.** Most installations do not need this: Claude Desktop, Claude Code
and other MCP clients at home (or over your VPN) use the
[local access](local-access.md) that the [Docker Compose install](docker.md) sets up
by default. Follow this guide only if you want **claude.ai, grok.com or another AI
platform on the web and on the phone**, also away from home. Those connect from their
own servers, so xomtra needs a public `https://` address, a publicly trusted certificate
and an OAuth sign-in.

Public reach (`XOMTRA_PUBLIC_REACH=direct`, formerly `XOMTRA_ACCESS_MODE=public`): a
port 443 forwarded on your router, with a fixed or a dynamic public IPv4 address (not
CGNAT). You sign in with a [Home Assistant account](ha-login.md) (default, ADR 081):
then any OAuth platform can add a connector, and each connector gets data only after you
confirm it with a pairing code (ADR 126 E). With Entra ID (`XOMTRA_AUTH_MODE=entra`,
[guide](entra-app-registration.md)) only Claude's servers reach `/mcp` for now.

## One access mode at a time

An installation runs **either** local **or** public access, never both:

| | Local (default) | Public |
| --- | --- | --- |
| Who connects to `/mcp` | MCP clients in your LAN or VPN (`LAN_CIDR`) | Home Assistant sign-in: any client, data only after confirmation; Entra ID: only Claude's servers (`CLAUDE_IP_RANGES`) |
| Sign-in of MCP clients | personal tokens `xmt_…` (page **AI assistants**) | OAuth: the platform registers itself, you sign in with your HA account (2FA) and confirm the connector; with HA also personal tokens |
| Certificate | Caddy's own local CA | Let's Encrypt (ACME DNS-01 at Cloudflare) |
| Reachable from the internet | no | port 443 |
| Admin GUI | `https://<local-host>/admin/` from `ADMIN_CIDR` | `https://<public-host>/admin/` from `ADMIN_CIDR` |

The mode is set **only in `.env`** and applied with
`docker compose up -d --force-recreate`; the admin GUI cannot switch it. The MCP server
starts with one way of checking callers (local: personal tokens; public: OAuth, with the
Home Assistant sign-in also personal tokens) and Caddy with one configuration
(`Caddyfile.local` or `Caddyfile`, chosen in `deploy/caddy/start.sh`). In the public mode
with the Home Assistant sign-in, whoever obtains a personal token can use it from the
internet: revoke the tokens you do not need.

`XOMTRA_AUTH_MODE` is independent of the access mode and sets who signs in where:

| `XOMTRA_AUTH_MODE` | Local access | Public access |
| --- | --- | --- |
| `ha` (default) | admin GUI: HA administrators; MCP: personal tokens | admin GUI and Claude connector: HA account with 2FA |
| `entra` | admin GUI: Entra ID ([switch](switch-sign-in.md)); MCP: personal tokens | admin GUI and Claude connector: Entra ID |
| `none` | development only, the server refuses to start unless it listens on loopback | the same |

In the local mode the MCP endpoint always takes personal tokens; `XOMTRA_AUTH_MODE`
only decides the sign-in of the admin GUI there. (The Home Assistant add-on uses its own
fixed combination: admin through HA Ingress, MCP with personal tokens.)

What changes when you switch to public:

- With the Home Assistant sign-in, Claude Desktop extensions and Claude Code keep
  working with a personal token against `https://<public-host>/mcp`, at home and away.
  (Not verified yet: a connector sign-in of Claude Code would likely register a
  `localhost` callback, which the client rules refuse; use a personal token.) With
  Entra ID they **stop working**: Caddy lets `/mcp` through only from Claude's IP
  ranges; use the claude.ai connector instead.
- With the Home Assistant sign-in, the page **AI assistants** lists, issues and revokes
  personal tokens, with the time and client address of their last use and a warning that
  a token works from the internet, and lists the sign-ins of the Claude connector with
  **Disconnect**. With Entra ID it explains that tokens belong to the local mode (see
  [the connector with Entra ID](entra-app-registration.md#the-claude-connector-with-entra-id));
  issued tokens stay stored and work again if you switch back (unless they expired or
  you revoked them).
- The page **Users** shows who may use the connector.

## 0. Requirements

All of these are required; the details and the reasons are in
[which installation to choose](choose-edition.md#2b-external-connector):

1. A working [Docker Compose installation](docker.md) with Home Assistant connected
   (steps 1–2 there, in the local mode). Start locally, check that it works, then switch.
2. **Your own domain** with its DNS at **Cloudflare** (the free plan is enough) and an
   A record for xomtra pointing to the public IPv4 address of your home network
   (static, or kept up to date by DDNS, see [dynamic IP](#dynamic-ip-ddns); not CGNAT:
   if the router's WAN address differs from what `curl -4 ifconfig.me` shows, a port
   forward cannot work).
3. **Port forward** on the router: TCP 443 from the WAN to the machine. No port 80.
4. Home Assistant users who will connect have **two-factor authentication**
   ([HA sign-in](ha-login.md#who-gets-in-adr-081)).
5. An assistant whose plan allows **custom connectors** (Claude, Grok or another platform).

## 1. Publish the server over HTTPS

Traffic path: Internet → router port forward 443 → machine → Caddy (TLS, IP rules) → MCP server.

1. **DNS (Cloudflare):** `A <public-host> → <public-ip>`, proxy status **DNS only**
   (grey cloud). With the orange cloud Caddy would see Cloudflare's addresses instead of
   the clients' and the IP rules and request limits could not work. With a dynamic
   address keep the record current, see [dynamic IP](#dynamic-ip-ddns).
2. **Cloudflare API token** for the certificate (ACME DNS-01), limited to your zone:
   see [Cloudflare API token](#cloudflare-api-token) below.
3. **Entra ID only, Claude's IP ranges** (`CLAUDE_IP_RANGES`): see
   [Claude's IP ranges](#claudes-ip-ranges) below. With the Home Assistant sign-in skip it.
4. **Router:** port forward TCP 443 from the WAN to the machine, port 443.
5. **The admin GUI from your LAN:** it moves to `https://<public-host>/admin/` and stays
   limited to `ADMIN_CIDR`. Set it to your admin machine's network only (the default,
   the private ranges without 172.16.0.0/12, is meant for the local mode). Your computer must reach that
   name at the machine: a local DNS record for `<public-host>` pointing to the machine's
   LAN address (router, Pi-hole; recommended), or NAT loopback in the router. With NAT
   loopback many routers also rewrite the source address (SNAT): Caddy then sees the
   router's LAN address instead of your computer's, and `ADMIN_CIDR` would have to
   include the router, which lets in every device that goes the same way. Prefer the
   local DNS record.

### Dynamic IP (DDNS)

With a dynamic public address the A record must follow it. Either way works; use one:

- **The router** updates the record, if it supports Cloudflare (many do, some only
  through a custom DDNS URL). Nothing to change in xomtra.
- **The `ddns` service** of the compose installation
  ([favonia/cloudflare-ddns](https://github.com/favonia/cloudflare-ddns), pinned by
  digest) checks the address every few minutes and updates the A record of
  `XOMTRA_PUBLIC_HOST`, DNS only, IPv4 only. It needs a **second** Cloudflare token
  (`Zone → DNS → Edit` on your zone, created like the [certificate token](#cloudflare-api-token)),
  never the certificate one. Cloudflare cannot limit a token to one record: whoever has it
  can change every record of the zone, so a zone just for xomtra is recommended. The
  token lives in a file, not in `.env`, readable only by the service:

  ```bash
  (
  set -eu
  D=$(docker ps -a --filter label=com.docker.compose.project=xomtra \
    --format '{{.Label "com.docker.compose.project.working_dir"}}' | head -n 1)
  case "$D" in */xomtra/deploy/compose) ;; *) echo "No xomtra installation found" >&2; exit 1;; esac
  cd "$D"
  trap 'stty echo < /dev/tty' EXIT
  trap 'exit 130' INT TERM HUP
  printf 'Cloudflare DDNS token (input hidden): ' > /dev/tty
  stty -echo < /dev/tty
  IFS= read -r T < /dev/tty
  stty echo < /dev/tty
  echo > /dev/tty
  case "$T" in ""|*[!A-Za-z0-9_-]*) echo "ERROR: that is not a Cloudflare API token" >&2; exit 1;; esac
  install -d -m 700 secrets
  (umask 077; printf '%s\n' "$T" > secrets/ddns-cloudflare-token)
  sudo chown 65534:65534 secrets/ddns-cloudflare-token
  docker compose --profile ddns up -d ddns
  sleep 10
  docker compose logs ddns | tail -n 5
  )
  ```

  The log shows the address it found and whether the record was updated. Without
  `--profile ddns` the service does not run; to stop it, `docker compose stop ddns`.

### Cloudflare API token

Caddy uses the token to create the `_acme-challenge` TXT record when it issues the
certificate and at every renewal (well before it expires). It needs to look up your zone and
edit its DNS records, nothing else.

1. In the Cloudflare dashboard open **My Profile → API Tokens → Create Token** and use
   the template **Edit zone DNS**.
2. **Permissions:** keep `Zone → DNS → Edit` and add a row `Zone → Zone → Read` (the
   Caddy plugin `caddy-dns/cloudflare` looks up the zone by its name, which needs it).
3. **Zone Resources:** `Include → Specific zone → <your-zone>`, the one domain with the
   A record. Not *All zones*.
4. Optional, **Client IP Address Filtering:** `Is in → <public-ip>`. Only with a static
   address: after an IP change the renewal fails until you update the filter. If the
   machine has public IPv6, add that address (or prefix) too, or skip the filter.
5. Optional, **TTL:** an end date. When the token expires, the next renewal fails and
   the certificate runs out within weeks; set a reminder and rotate it before.
   Without a TTL, rotate it at least once a year.
6. **Continue to summary → Create Token** and copy the value. Cloudflare shows it only
   once; if you lose it, roll it (below).

The token is a secret: with it anyone can change the DNS of your zone. Do not paste it
into a chat, an issue or a screenshot. It belongs only into `.env`, which is readable by
its owner only (`chmod 600`, the install sets it). The block asks for the token without
showing it (it does not end up in the shell history), checks it at Cloudflare (it refuses a
token that sees no zone or more than one), only then writes it to `.env` (replacing an
older value) and restarts only Caddy (in the local mode Caddy ignores the token):

```bash
(
set -eu
D=$(docker ps -a --filter label=com.docker.compose.project=xomtra \
  --format '{{.Label "com.docker.compose.project.working_dir"}}' | head -n 1)
case "$D" in */xomtra/deploy/compose) ;; *) echo "No xomtra installation found" >&2; exit 1;; esac
cd "$D"
trap 'stty echo < /dev/tty' EXIT
trap 'exit 130' INT TERM HUP
printf 'Cloudflare API token (input hidden): ' > /dev/tty
stty -echo < /dev/tty
IFS= read -r T < /dev/tty
stty echo < /dev/tty
echo > /dev/tty
case "$T" in ""|*[!A-Za-z0-9_-]*) echo "ERROR: that is not a Cloudflare API token" >&2; exit 1;; esac
API=https://api.cloudflare.com/client/v4
NET="ERROR: cannot reach api.cloudflare.com (network, proxy or firewall)"
R=$(printf 'Authorization: Bearer %s\n' "$T" | curl -sS -H @- "$API/user/tokens/verify") \
  || { echo "$NET" >&2; exit 1; }
case "$R" in *'"status":"active"'*) ;; *)
  echo "ERROR: Cloudflare does not accept the token (create it under My Profile -> API Tokens)" >&2
  exit 1;; esac
R=$(printf 'Authorization: Bearer %s\n' "$T" | curl -sS -H @- "$API/zones") \
  || { echo "$NET" >&2; exit 1; }
Z=$(printf '%s\n' "$R" | grep -o '"total_count":[0-9]*' | head -n 1 | cut -d: -f2)
case "$Z" in
  1) echo "OK: the token is active and sees one zone" ;;
  0|"") echo "ERROR: the token sees no zone, add Zone -> Zone -> Read" >&2; exit 1 ;;
  *) echo "ERROR: the token sees $Z zones, limit it to one (Zone Resources)" >&2; exit 1 ;;
esac
touch .env && chmod 600 .env
[ -z "$(tail -c 1 .env)" ] || echo >> .env
sed -i '/^CLOUDFLARE_API_TOKEN=/d' .env
printf 'CLOUDFLARE_API_TOKEN=%s\n' "$T" >> .env
docker compose up -d caddy
)
```

The check shows only that the token is active and which zones it sees; whether it may
edit DNS shows at the first certificate (`certificate obtained` in the Caddy log).

### Claude's IP ranges

**Entra ID only.** With the Home Assistant sign-in and `XOMTRA_PUBLIC_REACH=direct`
Caddy ignores this value (it says so at start) and you can skip this section.

claude.ai does not reach xomtra from your browser but from Anthropic's servers: they
register the connector, fetch tokens and call `/mcp`. With Entra ID Caddy lets those
paths through only from the addresses in `CLAUDE_IP_RANGES` and answers everyone else
with `403`. The value is a space separated list of CIDR ranges.

Anthropic publishes the ranges in its documentation:
[IP addresses → Outbound IP addresses](https://platform.claude.com/docs/en/api/ip-addresses),
"the stable IP addresses that Anthropic uses for outbound requests (for example, when
making MCP tool calls to external servers)". Take the **outbound** ranges, not the
inbound ones (those are where the API receives requests), and leave out the *phased out*
addresses. On 2026-12-01 the page listed:

```bash
CLAUDE_IP_RANGES=160.79.104.0/21 153.61.208.0/20
```

Check the page before you copy the line; if it lists other ranges, use those. Anthropic
states that the addresses "will not change without notice". Look again when the
connector suddenly fails with `403` (refused `/mcp` requests in the Caddy log alone are
normal: scanners try it all the time). To change the ranges later, put the new ones on the `R=`
line of this block and run it; it replaces the line in `.env` and recreates only Caddy:

```bash
(
set -eu
R='160.79.104.0/21 153.61.208.0/20'
D=$(docker ps -a --filter label=com.docker.compose.project=xomtra \
  --format '{{.Label "com.docker.compose.project.working_dir"}}' | head -n 1)
case "$D" in */xomtra/deploy/compose) ;; *) echo "No xomtra installation found" >&2; exit 1;; esac
cd "$D"
case "$R" in ""|*[!0-9a-fA-F.:/\ ]*) echo "ERROR: R must be CIDR ranges separated by spaces" >&2; exit 1;; esac
for c in $R; do
  case "$c" in
    *.*.*.*/[0-9]|*.*.*.*/[0-9][0-9]) min=16 max=32 ;;
    *:*/[0-9]|*:*/[0-9][0-9]|*:*/[0-9][0-9][0-9]) min=32 max=128 ;;
    *) echo "ERROR: $c is not a CIDR range (address/prefix)" >&2; exit 1 ;;
  esac
  p=${c##*/}
  [ "$p" -ge "$min" ] && [ "$p" -le "$max" ] \
    || { echo "ERROR: $c is too wide or invalid (/$min to /$max)" >&2; exit 1; }
done
set -- $R
R="$*"
touch .env && chmod 600 .env
[ -z "$(tail -c 1 .env)" ] || echo >> .env
sed -i '/^CLAUDE_IP_RANGES=/d' .env
printf 'CLAUDE_IP_RANGES=%s\n' "$R" >> .env
docker compose up -d caddy
grep '^CLAUDE_IP_RANGES=' .env
)
```

## 2. Switch to the public reach

Save the Cloudflare token first ([block above](#cloudflare-api-token)). Then in
`~/xomtra/deploy/compose` set in `.env` (keep the `*_IMAGE` lines you pinned; remove an
older `XOMTRA_ACCESS_MODE` line, both set to different modes stop the start):

```bash
XOMTRA_PUBLIC_REACH=direct
XOMTRA_AUTH_MODE=ha
XOMTRA_PUBLIC_HOST=<public-host>
ACME_EMAIL=<your e-mail for Let's Encrypt>
# Entra ID only: Claude's outbound ranges, see "Claude's IP ranges" above
#CLAUDE_IP_RANGES=160.79.104.0/21 153.61.208.0/20
# Home Assistant as this machine reaches it, the same URL as in the admin GUI
XOMTRA_HA_URL=http://<ha-address>:8123
# limit the admin GUI to your admin machine's network
ADMIN_CIDR=<admin-cidr>
```

`XOMTRA_HA_URL` is needed for the Home Assistant sign-in of the connector (xomtra
exchanges the sign-in code there); the token can stay in the admin GUI. If your browser
reaches Home Assistant under another address, also set `XOMTRA_HA_AUTH_URL`
([HA sign-in](ha-login.md#settings)). `XOMTRA_BASE_URL` follows from
`XOMTRA_PUBLIC_HOST` (`https://<public-host>`); set it only if it differs. `XOMTRA_LOCAL_HOST` and `LAN_CIDR` are ignored in this mode. Then:

```bash
docker compose up -d --force-recreate
docker compose logs caddy | grep -i "certificate obtained"
```

A missing value stops Caddy with `XOMTRA_PUBLIC_REACH=direct requires …`. The data, the
Home Assistant connection and the settings stay (they are in the volumes).

**Upgraded from an older version?** An installation with `XOMTRA_ACCESS_MODE=public`
keeps `/mcp` behind `CLAUDE_IP_RANGES` after the upgrade, and Caddy says at start how to
open it. Only `XOMTRA_PUBLIC_REACH=direct` written in `.env` together with
`XOMTRA_AUTH_MODE=ha` opens it to other platforms; nothing opens by itself. Caddy then
logs `/mcp, /token, /register, /revoke and /.well-known answer any client`.

What Caddy lets through:

| Path | From | Why |
| --- | --- | --- |
| `/authorize`, `/consent`, `/auth/callback` | anywhere | sign-in steps in **your browser** |
| `/mcp`, `/token`, `/register`, `/revoke`, `/.well-known/*` | Home Assistant sign-in: anywhere; Entra ID or the old `XOMTRA_ACCESS_MODE=public`: `CLAUDE_IP_RANGES` only | called by the platforms' servers and by clients with a personal token |
| `/admin`, `/admin/*` | `ADMIN_CIDR` only, then sign-in with the role `xomtra.Admin` | [admin GUI and Dagster UI](admin-gui.md) |
| `/healthz` | nobody (404) | internal health check only |

The browser paths only start or finish a sign-in; without a successful sign-in of an
allowed user they lead nowhere. An open `/mcp` answers only a valid token: a new
connector gets nothing but a pairing code until you confirm it, registrations and
requests are limited per network, and a platform whose callback host is not on
**Allowed platforms** cannot be confirmed (ADR 126 E).

Checks from outside your network (e.g. your phone on mobile data):

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://<public-host>/mcp        # 401 (HA), 403 (Entra ID)
curl -s -o /dev/null -w '%{http_code}\n' https://<public-host>/authorize          # 400 (reached, no params)
curl -s -o /dev/null -w '%{http_code}\n' https://<public-host>/admin/             # 403 (outside ADMIN_CIDR)
```

## 3. Add a connector

The steps differ by platform; the confirmation with the pairing code is the same for all.

### Claude (claude.ai, Claude Desktop, phone)

claude.ai → **Settings → Connectors → Add custom connector**

- Name: `xomtra`
- URL: `https://<public-host>/mcp`
- Advanced settings: leave OAuth client ID/secret **empty** (Claude registers itself
  dynamically at xomtra's OAuth proxy).

Click **Connect**: you see xomtra's consent page, then the Home Assistant sign-in (with
2FA; with Entra ID the Microsoft sign-in), then you are back in claude.ai. With Home
Assistant your browser must reach HA's sign-in page while you connect, so connect at
home or over VPN; afterwards the connector works from anywhere
([details](ha-login.md#connect-at-home-use-it-anywhere)).

### Grok (grok.com)

In grok.com open the connector settings and add a custom MCP connector with the URL
`https://<public-host>/mcp`, leaving any client ID and secret empty: Grok registers
itself (as `Grok`, callback `grok.com`). Connect, sign in with your Home Assistant
account as above, then confirm the connector with its pairing code. `grok.com` is on
**Allowed platforms** by default. (The exact menu names in grok.com change; the URL is all
xomtra needs.)

### Other platforms

Any platform that supports remote MCP servers with OAuth and dynamic client
registration should work the same way (ChatGPT, for example; not tested yet). Its callback
host must be on **AI assistants → Allowed platforms** before you can confirm it; an admin
adds it there.
Clients without OAuth use a personal token from **AI assistants**.

### Confirm the connector

**Home Assistant sign-in.** A new connector starts **pending**,
without a role (ADR 126): in a new chat ask Claude to call `whoami`; it answers only with
a six-digit **pairing code** (in Grok ask it the same way). Within an hour open the admin GUI from `ADMIN_CIDR`,
**AI assistants**, find the pending connector and enter the code; as an admin you also choose
the connector's role there (`xomtra.Reader` by default). Only connectors whose callback
host is on **AI assistants → Allowed platforms** can be confirmed (`claude.ai`,
`claude.com`, `grok.com`, `chatgpt.com` and `deepseek.com` are switched on by default). The fifth wrong code disconnects the connector; an
unconfirmed one ends after an hour and you connect again. Never give the code to anyone:
whoever confirms it gives that connector access.

With Entra ID there is no pairing code yet: the connector gets the role of your user on
**Users** right away ([details](entra-app-registration.md#the-claude-connector-with-entra-id)).

## 4. Verify

In a new chat with the connector enabled, ask Claude to call `whoami` and
`server_info`. Expected:

- before the confirmation `whoami` shows only the pairing code; afterwards your name and
  the role you chose for the connector (Home Assistant sign-in), with Entra ID the role
  your user has on **Users**,
- a Home Assistant user without two-factor authentication, or without a role on the
  page **Users**, cannot finish the sign-in,
- disconnecting the connector and reconnecting works; restarting the `mcp` container
  does not force a new sign-in (stable `XOMTRA_JWT_SIGNING_KEY` + `/data` volume),
- with Entra ID the Caddy access log shows `/mcp` requests only from `CLAUDE_IP_RANGES`;
  with the Home Assistant sign-in **AI assistants** shows the connector as confirmed, with
  its platform and last use.

## Change the public name

The name in `XOMTRA_PUBLIC_HOST` is also part of the sign-in addresses of the admin GUI and
the MCP server, and both read it only when they start. `docker compose up -d` (also with
`caddy` at the end) recreates Caddy, but not these two: the page opens under the new name
and the sign-in still returns to the old one. So:

1. Point the A record of the new name to your public IP address, and the local DNS record
   to the machine. If the name is in another Cloudflare zone, save a token for that zone
   first ([token block](#cloudflare-api-token)).
2. With Entra ID add the redirect URIs of the new name
   ([Entra ID app registration](entra-app-registration.md#local-access-or-access-from-the-internet)).
3. Change `XOMTRA_PUBLIC_HOST` in `.env` (and `XOMTRA_BASE_URL`, if you set it), then
   recreate everything:

   ```bash
   docker compose up -d --force-recreate
   ```

   If you use the `ddns` service, add its profile:
   `docker compose --profile ddns up -d --force-recreate`.
4. Add the connectors again with the new URL and confirm them, and change the URL in the
   clients that use a personal token.

## Rotate the Cloudflare token

Rotate it at least once a year, before its TTL ends, and at once if it may have leaked
(a shared screenshot, a copied `.env`, a lost backup):

1. Cloudflare dashboard → **My Profile → API Tokens** → the token's menu **⋯ → Roll**.
   The old value stops working at once and the new one is shown once.
2. Run the [token block](#cloudflare-api-token) again and paste the new value. It
   replaces the line in `.env` and restarts Caddy; the certificate stays.

Caddy needs the token only to issue and renew, so a short gap between the two steps does
not interrupt the connector. If you suspect a leak, also check the zone's DNS records
and its audit log in Cloudflare for changes you did not make.

## Back to local access

Set `XOMTRA_PUBLIC_REACH=none` in `.env` (the public values can stay, they are ignored)
and run `docker compose up -d --force-recreate`; stop the `ddns` service if it runs
(`docker compose stop ddns`). Remove the connectors in the platforms, the
port forward and, if you no longer need them, the DNS record and the Cloudflare tokens.
Clients use personal tokens again; the admin GUI is back at `https://<local-host>/admin/`.
With Entra ID the app registration also needs the redirect URI of the local address,
`https://<local-host>/admin/auth/callback`, or the admin sign-in fails
([Entra ID app registration](entra-app-registration.md#local-access-or-access-from-the-internet)).
