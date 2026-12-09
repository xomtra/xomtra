# Access from the internet (Claude connector, OAuth)

**Advanced, optional.** Most installations do not need this: Claude Desktop, Claude Code
and other MCP clients at home (or over your VPN) use the
[local access](local-access.md) that the [Docker Compose install](docker.md) sets up
by default. Follow this guide only if you want **claude.ai on the web and on the phone**,
also away from home. Those connect from Anthropic's servers, so xomtra needs a public
`https://` address, a publicly trusted certificate and an OAuth sign-in.

Public access mode (`XOMTRA_ACCESS_MODE=public`): Claude reaches xomtra through
Anthropic's servers and you sign in with a [Home Assistant account](ha-login.md)
(default, ADR 081) or, optionally, with Entra ID (`XOMTRA_AUTH_MODE=entra`,
[guide](entra-app-registration.md)).

## One access mode at a time

An installation runs **either** local **or** public access, never both:

| | Local (default) | Public |
| --- | --- | --- |
| Who connects to `/mcp` | MCP clients in your LAN or VPN (`LAN_CIDR`) | only Claude's servers (`CLAUDE_IP_RANGES`) |
| Sign-in of MCP clients | personal tokens `xmt_…` (page **MCP tokens**) | OAuth: Claude registers itself, you sign in with your HA account (2FA) |
| Certificate | Caddy's own local CA | Let's Encrypt (ACME DNS-01 at Cloudflare) |
| Reachable from the internet | no | port 443 |
| Admin GUI | `https://<local-host>/admin/` from `ADMIN_CIDR` | `https://<public-host>/admin/` from `ADMIN_CIDR` |

The mode is set **only in `.env`** and applied with
`docker compose up -d --force-recreate`; the admin GUI cannot switch it. The MCP server
starts with one way of checking callers (personal tokens or OAuth) and Caddy with one
configuration (`Caddyfile.local` or `Caddyfile`, chosen in `deploy/caddy/start.sh`).
Accepting personal tokens on a public address would let anyone who obtains a token use
it from the internet, so the two are not mixed.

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

- Claude Desktop extensions and Claude Code with personal tokens **stop working** for
  now: Caddy lets `/mcp` through only from Claude's IP ranges. Use the claude.ai connector
  instead (it also appears in Claude Desktop when you are signed in with the same
  account). With the Home Assistant sign-in `/mcp` takes personal tokens in the public
  mode too, so once the public reach replaces the IP filter (ADR 126), Claude Code
  connects with a personal token. (Not verified yet: a connector sign-in of Claude Code
  would likely register a `localhost` callback, which the client rules refuse.)
- With the Home Assistant sign-in, the page **MCP tokens** lists, issues and revokes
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
   (static, or kept up to date by DDNS; not CGNAT).
3. **Port forward** on the router: TCP 443 from the WAN to the machine. No port 80.
4. Home Assistant users who will connect have **two-factor authentication**
   ([HA sign-in](ha-login.md#who-gets-in-adr-081)).
5. A Claude plan with **custom connectors**.

## 1. Publish the server over HTTPS

Traffic path: Internet → router port forward 443 → machine → Caddy (TLS, IP rules) → MCP server.

1. **DNS (Cloudflare):** `A <public-host> → <public-ip>`, proxy status **DNS only**
   (grey cloud). With the orange cloud Caddy would see Cloudflare's addresses instead of
   Claude's and the IP rules could not work.
2. **Cloudflare API token** for the certificate (ACME DNS-01), limited to your zone:
   see [Cloudflare API token](#cloudflare-api-token) below.
3. **Claude's IP ranges** (`CLAUDE_IP_RANGES`): see [Claude's IP ranges](#claudes-ip-ranges)
   below.
4. **Router:** port forward TCP 443 from the WAN to the machine, port 443.
5. **The admin GUI from your LAN:** it moves to `https://<public-host>/admin/` and stays
   limited to `ADMIN_CIDR`. Set it to your admin machine's network only (the default,
   the private ranges without 172.16.0.0/12, is meant for the local mode). Your computer must reach that
   name at the machine: a local DNS record for `<public-host>` pointing to the machine's
   LAN address (router, Pi-hole; recommended), or NAT loopback in the router.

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

claude.ai does not reach xomtra from your browser but from Anthropic's servers: they
register the connector, fetch tokens and call `/mcp`. Caddy lets those paths through
only from the addresses in `CLAUDE_IP_RANGES` and answers everyone else with `403`. The
value is a space separated list of CIDR ranges.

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

## 2. Switch to the public mode

Save the Cloudflare token first ([block above](#cloudflare-api-token)). Then in
`~/xomtra/deploy/compose` add to `.env` (keep the `*_IMAGE` lines you pinned):

```bash
XOMTRA_ACCESS_MODE=public
XOMTRA_PUBLIC_HOST=<public-host>
ACME_EMAIL=<your e-mail for Let's Encrypt>
# Claude's outbound ranges, see "Claude's IP ranges" above (state 2026-12-01)
CLAUDE_IP_RANGES=160.79.104.0/21 153.61.208.0/20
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

A missing value stops Caddy with `XOMTRA_ACCESS_MODE=public requires …`. The data, the
Home Assistant connection and the settings stay (they are in the volumes).

What Caddy lets through:

| Path | From | Why |
| --- | --- | --- |
| `/authorize`, `/consent`, `/auth/callback` | anywhere | sign-in steps in **your browser** |
| everything else (`/mcp`, `/token`, `/register`, `/.well-known/*`) | `CLAUDE_IP_RANGES` only | called by Claude's servers |
| `/admin`, `/admin/*` | `ADMIN_CIDR` only, then sign-in with the role `xomtra.Admin` | [admin GUI and Dagster UI](admin-gui.md) |
| `/healthz` | nobody (404) | internal health check only |

The browser paths only start or finish a sign-in; without a successful sign-in of an
allowed user they lead nowhere. Clients that connect from your own machine instead of
Claude's servers (e.g. a local MCP client) are blocked by design.

Checks from outside Claude's ranges (e.g. your phone on mobile data):

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://<public-host>/mcp        # 403
curl -s -o /dev/null -w '%{http_code}\n' https://<public-host>/authorize          # 400 (reached, no params)
```

## 3. Add the connector in claude.ai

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

**Confirm the connector (Home Assistant sign-in).** A new connector starts **pending**,
without a role (ADR 126): in a new chat ask Claude to call `whoami`; it answers only with
a six-digit **pairing code**. Within an hour open the admin GUI from `ADMIN_CIDR`,
**MCP tokens**, find the pending connector and enter the code; as an admin you also choose
the connector's role there (`xomtra.Reader` by default). Only connectors whose callback
host is on **MCP tokens → Allowed platforms** can be confirmed (`claude.ai` and
`claude.com` are there by default). The fifth wrong code disconnects the connector; an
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
- the Caddy access log shows `/mcp` requests only from `CLAUDE_IP_RANGES`.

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

Set `XOMTRA_ACCESS_MODE=local` in `.env` (the public values can stay, they are ignored)
and run `docker compose up -d --force-recreate`. Remove the connector in claude.ai, the
port forward and, if you no longer need it, the DNS record and the Cloudflare token.
Clients use personal tokens again; the admin GUI is back at `https://<local-host>/admin/`.
With Entra ID the app registration also needs the redirect URI of the local address,
`https://<local-host>/admin/auth/callback`, or the admin sign-in fails
([Entra ID app registration](entra-app-registration.md#local-access-or-access-from-the-internet)).
