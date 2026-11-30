# Docker Compose: install with one command (local access)

xomtra on any Linux machine with Docker (a virtual machine, a mini PC, a NAS). Nothing to
fill in before the start (ADR 077): the internal passwords and keys are generated on the
first start, and Home Assistant is connected in the browser afterwards.

This guide sets up **local access**, the default: xomtra is reachable only in your LAN
(or over your VPN), and Claude Desktop, Claude Code and other MCP clients connect with
personal tokens. No domain, port forward or public certificate is needed. claude.ai on
the web and on the phone needs **access from the internet** instead, a separate,
advanced setup on top of this one: [Claude connector](claude-connector.md). An
installation runs one of the two, not both.

Requirements: Docker Engine with the Compose plugin v2 ([official install](https://docs.docker.com/engine/install/),
check with `docker compose version`), 2 CPU
cores and 4 GB RAM, a few GB of disk,
and Home Assistant reachable from this machine, usually on port 8123
(`http://<ha-address>:8123`).

Tools: `curl` to download the release (`sudo apt-get install -y curl` on Debian and
Ubuntu, `sudo dnf install -y curl` on Fedora and RHEL); git is not needed. Verifying the
signatures of the images is optional, with cosign in its container
([releasing.md](../releasing.md#installing-a-release)).

## 0. Address (optional, before the first start)

Nothing is needed: without settings xomtra uses this machine's LAN address
(`https://192.168.1.20/`). Reserve that address in your router so that DHCP does not
change it.

If you want a name instead (`https://xomtra.home.arpa/`), set it in step 1 after the download
and before the first `docker compose up`:

```bash
echo 'XOMTRA_LOCAL_HOST=xomtra.home.arpa' >> .env   # in xomtra/deploy/compose
```

The name only has to resolve to this machine on the clients (browser, Claude Desktop,
Claude Code), e.g. a DNS record in your router or Pi-hole; the server itself does not
look it up, and no public DNS or internet access is needed. xomtra then answers only
under that name, not under the IP address.

You can change it later (see [Optional settings](#optional-settings-env)), so a final
name is not a precondition; it only saves you from updating the clients afterwards.

## 1. Start

Download the release, check it, start the stack and print the setup link:

```bash
VERSION=0.13.0
curl -fLO "https://github.com/xomtra/xomtra/releases/download/v$VERSION/xomtra-$VERSION-compose.tar.gz"
curl -fLO "https://github.com/xomtra/xomtra/releases/download/v$VERSION/SHA256SUMS"
sha256sum --ignore-missing -c SHA256SUMS
tar -xzf "xomtra-$VERSION-compose.tar.gz"
cd xomtra/deploy/compose
docker compose up -d && docker compose exec admin xomtra-admin setup-link
```

The archive `xomtra-<version>-compose.tar.gz` (a release asset) holds the directory
`xomtra/deploy/compose` of the release tag; `sha256sum` must print `OK`. The latest
version is on the [releases page](https://github.com/xomtra/xomtra/releases). A clone
of the tag (`git clone --depth 1 --branch v$VERSION https://github.com/xomtra/xomtra.git`)
gives the same directory.

`docker compose up -d` returns once the admin GUI is up (it waits for the databases,
which takes a minute or two on the first start); the second command then prints the
one-time setup link for step 2. `docker compose up -d` alone does not print it: run
`docker compose exec admin xomtra-admin setup-link` afterwards.

On the first start the service `secrets-init`:

- generates every internal password and key into the Docker volume `secrets` (each
  service gets a file with only the values it needs, readable only by its user);
- finds this machine's address in the LAN; the admin GUI is then at
  `https://<that address>/admin/` (the local access mode, LAN only). Open it the first
  time through the setup link (step 2).

Later starts keep everything; a new version only adds keys it introduces.

## 2. Connect Home Assistant

The installation ends with the one-time setup link:

```text
Finish the setup of xomtra in a browser on your network:

    https://192.168.1.20/admin/setup?code=ABCD-EFGH-IJKL-MNOP-QRST-UVWX-YZ23-4567
```

The link works **once**, for 24 hours (ADR 098). Print a new one at any time with
`docker compose exec admin xomtra-admin setup-link`; one is also in the log of the admin
container (`docker compose logs admin`) after every start until Home Assistant is
connected.

Open it in a browser in your LAN. The browser warns about the certificate (xomtra uses
its own certificate authority in the LAN, see [local access](local-access.md#2-trust-the-servers-certificate));
continue to the page. Enter:

- **Home Assistant URL** as this machine reaches it, e.g. `http://192.168.1.10:8123`;
- a **long-lived access token** of a user for xomtra. In Home Assistant create a user
  (it does not need to be an administrator), sign in as that user, open its profile →
  Security → Long-lived access tokens → Create token.

xomtra checks the connection before it saves it; the token is stored encrypted in its
database, not in a file. The code stops working once Home Assistant is connected. The
live stream and the history import start right away (within 15 seconds).

## 3. Sign in and connect Claude

Open `https://<address>/admin/` and sign in with your **Home Assistant administrator**
account. Then continue with [local access](local-access.md#3-issue-a-token): issue a
personal token and connect Claude Desktop, Claude Code or another MCP client.

To change the Home Assistant URL or token later: Overview → "Change the Home Assistant
URL or token" (signed-in administrators only). The live stream picks up a new token
after `docker compose restart ingest-stream`.

## Optional settings (.env)

Every setting has a default. To change one, copy `.env.example` to `.env` and set only
what you need, for example:

| Setting | Default | When to change it |
| --- | --- | --- |
| `XOMTRA_LOCAL_HOST` | the LAN address found at start | a DNS name (`xomtra.home.arpa`), or the address changes (DHCP) |
| `ADMIN_CIDR` | all private ranges | limit the admin GUI to your admin machine's network |
| `LAN_CIDR` | all private ranges | limit who may use the MCP endpoint |
| `XOMTRA_HA_URL`, `XOMTRA_HA_TOKEN` | entered in the admin GUI | non-interactive install (they win over the GUI) |
| `XOMTRA_TIMEZONE` | the time zone of the connected Home Assistant | another time zone than Home Assistant's (an IANA name such as `Europe/Prague`) |

**Time zone (ADR 108).** The lake stores UTC. The time zone decides when the daily jobs
run (retention 03:30, catalog 04:15, weekly findings Monday 07:00), where days and weeks
of the MCP tools begin, and the hour of the day and day of the week in the analyses. The
first of these wins:

1. the time zone chosen in the admin GUI (*Analysis parameters*, section *Time zone*);
2. `XOMTRA_TIMEZONE`;
3. for an installation upgraded from 0.11 or older without `XOMTRA_TIMEZONE`: UTC, as
   before the upgrade (*Follow Home Assistant* in the admin GUI removes this pin);
4. the time zone of the connected Home Assistant (Settings → System → General);
5. the container's `TZ` (not set by default);
6. UTC, with a warning in the log and in the admin GUI.

The admin GUI shows the time zone in use and its source. A change takes effect within
10 minutes without a restart; a change in Home Assistant counts only where no source
above it is set.

`./init-env.sh` asks these questions and writes `.env` for you (answer `local` to the
access mode). After changing `.env`,
run `docker compose up -d --force-recreate`: the address is part of the links of the
admin GUI and of the Home Assistant sign-in, and services that did not change otherwise
would keep the old one. The data, tokens and the Home Assistant connection stay (they
are in the volumes).

The address is found at every start. If the machine gets a new address from DHCP, or
you change `XOMTRA_LOCAL_HOST` later, run `docker compose up -d --force-recreate`. Caddy
issues the certificate for the new address from the same local CA, so clients that
trust the CA keep trusting the server; only the URL in the clients (MCP endpoint,
bookmarks) has to be updated.

## Access from the internet (optional)

Only for claude.ai on the web and on the phone. It replaces the local access (personal
tokens stop working) and needs your own domain at Cloudflare, a port forward and
Claude's IP ranges; it is switched in `.env`, not in the admin GUI. Step by step:
[Claude connector](claude-connector.md).

## Backups

Back up the Docker volumes `secrets` (passwords and keys), `postgres-data` (catalog,
tokens, settings, the Home Assistant connection), `seaweedfs-data` (the lake) and
`caddy-data` (the local CA), and `.env` if you have one. Without the volume `secrets`
the databases and the stored Home Assistant token cannot be opened. A snapshot of the
whole virtual machine is the simplest robust backup; a cold backup (stack stopped for a
few minutes) and a hot backup (Postgres dump first, then the lake files through S3),
each with its restore, are in [backup.md](backup.md).

## Upgrade

Read the upgrade notes of the new version in the
[CHANGELOG](https://github.com/xomtra/xomtra/blob/main/CHANGELOG.md), back up
([backup.md](backup.md)), then unpack the new archive over the old one in the same
parent directory (your `.env` is not in the archive and stays) and start it:

```bash
VERSION=<new version>
curl -fLO "https://github.com/xomtra/xomtra/releases/download/v$VERSION/xomtra-$VERSION-compose.tar.gz"
curl -fLO "https://github.com/xomtra/xomtra/releases/download/v$VERSION/SHA256SUMS"
sha256sum --ignore-missing -c SHA256SUMS
tar -xzf "xomtra-$VERSION-compose.tar.gz"
cd xomtra/deploy/compose
docker compose up -d
```

With a clone instead: `git fetch --tags && git checkout v<new version>` in it, then
`docker compose up -d`.

Lines `XOMTRA_MCP_IMAGE`, `XOMTRA_INGEST_IMAGE` and `XOMTRA_CADDY_IMAGE` in your `.env`
(an `.env` copied from an `.env.example` before 0.12 has them) pin the images of the old
version: the stack then keeps running the old images and the service `migrate` fails.
Remove or comment them out before `docker compose up -d`, unless you pin on purpose
(then set the lines of the new release's `xomtra-<version>-images.env`):

```bash
grep -n '_IMAGE=' .env
sed -i.bak -e '/^XOMTRA_MCP_IMAGE=/s/^/#/' -e '/^XOMTRA_INGEST_IMAGE=/s/^/#/' \
  -e '/^XOMTRA_CADDY_IMAGE=/s/^/#/' .env
rm .env.bak   # the copy holds the same secrets as .env
```

### Schema versions and going back

Every start runs `migrate` and `ducklake-init` before the other services: numbered
migrations bring the tables of the databases (`audit`, `ops`) and of the lake to the
schema of the new version, and each records its version in a table `xomtra_schema`
(ADR 101; the lake in `meta.xomtra_schema`, reported by `docker compose logs
ducklake-init`). See where the databases stand:

```bash
docker compose run --rm migrate status
```

```text
{"app_version": "0.12.0", "components": [{"component": "audit", "database": "audit", "version": 2, "code": 2}, {"component": "ops", "database": "ops", "version": 1, "code": 1}]}
```

There is no downgrade. An older version refuses to start on databases a newer one has
migrated (`docker compose logs migrate ducklake-init`: "has schema version …, but this version of
xomtra knows only up to …"); nothing is changed then. To go back, restore the backup
taken before the upgrade ([backup.md](backup.md)) and start the old version. The
upgrade notes in the CHANGELOG say when a version changes the schema.

## Upgrading from a version with secrets in .env

Installations before ADR 077 keep their passwords in `.env` (written by the old
`init-env.sh`). On the first start of the new version `secrets-init` takes them over
into the volume `secrets`, so the Postgres roles and S3 keys keep matching
(`docker compose logs secrets-init` says "taken over from .env"). Afterwards the lines
`POSTGRES_PASSWORD`, `*_PG_PASSWORD`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`,
`XOMTRA_JWT_SIGNING_KEY` and `XOMTRA_ADMIN_SESSION_KEY` can be deleted from `.env`;
values in the volume always win. `XOMTRA_HA_URL` and `XOMTRA_HA_TOKEN` in `.env` keep
working; to move them to the admin GUI, delete them from `.env`, run
`docker compose up -d` and use the setup link.

## Uninstall

To remove xomtra with its data, images, the clients' extension and certificate and the
token in Home Assistant, see [uninstall.md](uninstall.md).
