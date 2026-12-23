# Sign-in with a Home Assistant account

Sign-in with a Home Assistant account is the default (`XOMTRA_AUTH_MODE=ha`, ADR 053 and
ADR 081): the people of your household sign in to xomtra with their Home Assistant
account, with no Entra tenant, app registration or extra passwords. Microsoft Entra ID
remains an option ([guide](entra-app-registration.md)). It applies to

* the admin GUI (only HA administrators), in both access modes, and
* the Claude connector in the [public access mode](claude-connector.md): Claude
  registers with xomtra, xomtra sends your browser to the HA sign-in page.

In the [local access mode](local-access.md) MCP clients use personal tokens instead;
HA sign-in is then used for the admin GUI only.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `XOMTRA_AUTH_MODE` | `ha` | `entra` for Entra ID instead |
| `XOMTRA_HA_URL` | – | HA as the xomtra server reaches it (token exchange, identity) |
| `XOMTRA_HA_AUTH_URL` | `XOMTRA_HA_URL` | HA as **your browser** reaches it (sign-in page) |
| `XOMTRA_HA_REQUIRE_MFA` | `true` | Claude connector and admin GUI: only HA users with two-factor authentication (`false` turns it off for both) |
| `XOMTRA_SESSION_DAYS` | `180` | Claude connector: a sign-in ends this many days after it started (7–365); at most 30 while xomtra does not see HA's current user list (no HA administrator signed in to the admin GUI lately) |
| `XOMTRA_ACCESS_TOKEN_MINUTES` | `60` | Claude connector: lifetime of one access token (15–60); Claude renews it against the sign-in, without Home Assistant |
| `XOMTRA_HA_ROLE_MAP` | `admin=xomtra.Admin,user=` | role of HA administrators (and the owner): `xomtra.Admin` or empty; `user=` must stay empty, other HA users get their role on the page Users (any other value is a start error) |
| `XOMTRA_HA_ALLOWED_USERS` | empty | optional hard limit: comma separated HA user ids (not names, which are not unique); nobody else may sign in at all |
| `XOMTRA_BASE_URL` | – | xomtra's own URL; it is the `client_id` xomtra presents to HA |

Nothing has to be registered in Home Assistant: HA identifies clients by their URL
(IndieAuth) and accepts the redirect back to `<base-url>/auth/callback` and
`<base-url>/admin/auth/callback` because they are on the same host as the client id.

## Who gets in (ADR 081)

Home Assistant only says **who** someone is; the **role** is xomtra's own (ADR 097 B).

* **HA administrators and the owner** get the role `xomtra.Admin`.
* **Other HA users** (children, guests, tablet accounts) get **no access** until an
  administrator gives them the role `xomtra.Reader` on the admin page **Users**. A user
  appears there after their first sign-in (admin GUI or Claude connector). With the
  role Reader they sign in to the admin GUI for their **own MCP tokens** only: no
  settings, no audit log, no other pages.
* A changed role applies at once in the admin GUI and within 30 seconds to the user's
  tokens. **Disconnect everywhere** on the page Users ends all sessions of a user.
* xomtra notices users removed or deactivated in Home Assistant, and changed admin
  rights, when an administrator of Home Assistant signs in to the admin GUI: xomtra
  lists HA's users once with that administrator's own token, right before revoking it
  (**Refresh the list of users** on the page Users does the same). xomtra's own Home
  Assistant account must not be an administrator (see
  [Docker, step 3](docker.md#3-connect-home-assistant)), so it cannot read the list.
  Without a recent list the page Users says so: after you remove someone in Home
  Assistant, also click **Disconnect everywhere** for them.
* For the Claude connector and the admin GUI the HA user needs **two-factor
  authentication** (Home Assistant → profile → Security → Multi-factor authentication
  modules). Without it the sign-in is refused with a hint naming both ways out (turn on
  2FA, or `XOMTRA_HA_REQUIRE_MFA=false` with its risk) and the page Users still lists
  the user. In the Home Assistant add-on the admin GUI opens through Home Assistant
  itself, so there Home Assistant's own sign-in decides: turn on 2FA for its
  administrators.

## How it works

1. Your browser goes to HA's sign-in page (`XOMTRA_HA_AUTH_URL/auth/authorize`) and you
   sign in, with 2FA.
2. xomtra exchanges the code at `XOMTRA_HA_URL/auth/token` and asks HA who you are
   (WebSocket `auth/current_user`): name, admin flag, two-factor authentication.
3. If you may use xomtra, xomtra records a **session** (connector sign-ins are listed on the page AI assistants) and **revokes your
   HA token right away**, for the admin GUI and for the Claude connector alike. No HA
   token of yours stays in xomtra; HA tokens have no scopes and would carry all your
   rights.
4. A new connector starts **pending**, without a role (ADR 126): only if the callback
   is https or loopback, it is recorded with the platform of that callback. Ask it
   `whoami`: it answers with a six-digit pairing code and nothing else. Confirm the code
   within an hour on the page AI assistants (only on a platform the admin allowed);
   otherwise the connector ends and you connect again. Never give the code to anyone.
5. Claude gets xomtra's own tokens. Every request is checked against the session and
   the access list and, when xomtra's own Home Assistant connection may list users,
   against HA's user directory (refreshed at an administrator's sign-in).

## Connect at home, use it anywhere

You need a browser that reaches Home Assistant **only when you connect** the connector.
Afterwards Claude's requests come from Anthropic's servers, not from your phone, and
xomtra no longer needs your HA sign-in. So: connect the connector at home (or over VPN),
then use Claude on your phone anywhere.

If Home Assistant is reachable from the internet anyway (Home Assistant Cloud or your
own reverse proxy), set `XOMTRA_HA_AUTH_URL` to that address and you can connect from
anywhere. xomtra does not make Home Assistant reachable from the internet itself.

You connect again when:

* the session ends (`XOMTRA_SESSION_DAYS`, default 180 days after the sign-in, but 30 days
  when no Home Assistant administrator signed in to the admin GUI lately, because xomtra
  then does not see HA's current user list); in the last 14 days `server_info` asks the
  assistant to tell you,
* an administrator disconnects it on the page AI assistants, removes your role on the page Users, or removes
  or deactivates your HA user,
* `XOMTRA_JWT_SIGNING_KEY` changes or the `/data` volume of the MCP server is lost,
* you disconnect the connector in Claude or sign in with another Claude account,
* an old refresh token of the connector is used again more than a minute after it was
  exchanged: xomtra takes it as stolen and ends the sign-in.

Claude then shows that the connector needs to be connected again. Nothing is lost.

## Limits

* HA is not a full identity provider: no conditional access. Two-factor authentication
  is enforced by xomtra for the Claude connector and the admin GUI
  (`XOMTRA_HA_REQUIRE_MFA`) as "the user has it turned on"; whether HA asked for the
  second factor at this sign-in is HA's decision (the trusted networks provider skips
  it), so do not use trusted networks where xomtra's sign-in page is reached. If HA's
  sign-in page is reachable from the internet, also turn on HA's `ip_ban_enabled` and
  `login_attempts_threshold`.
* xomtra learns about removed or deactivated HA users from HA's user list, which only
  an administrator can read. xomtra's own HA user is never one (ADR 126), so the admin
  GUI reads the list when an HA administrator signs in to it, or with **Refresh the list
  of users** on the page Users. Until then a user removed or deactivated in HA keeps
  the connector until the session ends (at most 30 days after the sign-in, ADR 098) or
  an administrator disconnects them on the page Users.
* Audit records carry `idp = ha`, the HA user id as subject and the HA display name.
  Every sign-in of the connector is recorded as `connector:sign_in` (allowed or denied,
  with `ha_token_revoked`), a refused session as `connector:session_refused`, a sign-in
  ended because an old refresh token was used again as `connector:refresh_reused`, role
  changes and disconnects on the page Users as `admin:access_role` and
  `admin:access_disconnect`.
