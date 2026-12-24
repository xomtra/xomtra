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
check with `docker compose version`; Docker Engine 28.3.3 or newer is recommended for its
network fixes, `docker version --format '{{.Server.Version}}'` prints yours) on amd64 (the images are not built for arm64
yet), 2 CPU cores, at least 8 GB RAM, an SSD with 20 GB of free
space to start (a year of state history needs more, see [Disk space](#disk-space)), and Home Assistant
reachable from this machine, usually on port 8123 (`http://<ha-address>:8123`).

Tools: `curl` to download the release (`sudo apt-get install -y curl` on Debian and
Ubuntu, `sudo dnf install -y curl` on Fedora and RHEL); git is not needed. Verifying the
signatures of the images is optional, with cosign in its container
([releasing.md](../releasing.md#installing-a-release)).

## 1. Install

Copy the whole block into a terminal on the server (as a user who may run `docker`) and
press Enter. It downloads the release, checks it against `SHA256SUMS`, unpacks it into
`~/xomtra`, pins the images of the release, starts the stack and prints the setup link
for step 3. Nothing has to be filled in:

```bash
(
set -eu
VERSION=0.18.0
if [ -n "$(docker ps -aq --filter label=com.docker.compose.project=xomtra)" ]; then
  echo "xomtra is already installed on this machine; use the upgrade" >&2; exit 1
fi
if [ -n "$(docker volume ls -q --filter label=com.docker.compose.project=xomtra)" ]; then
  echo "Data of an earlier xomtra are still here (docker volume ls); restore or delete them first" >&2; exit 1
fi
T=$(mktemp -d)
for f in SHA256SUMS "xomtra-$VERSION-compose.tar.gz" "xomtra-$VERSION-images.env"; do
  curl -fsSL -o "$T/$f" "https://github.com/xomtra/xomtra/releases/download/v$VERSION/$f"
done
(cd "$T" && grep -E "  xomtra-$VERSION-(compose\.tar\.gz|images\.env)\$" SHA256SUMS > sums \
  && [ "$(wc -l < sums)" -eq 2 ] && sha256sum -c sums)
tar -xzf "$T/xomtra-$VERSION-compose.tar.gz" -C "$HOME"
cd "$HOME/xomtra/deploy/compose"
touch .env && chmod 600 .env
sed -i '/^XOMTRA_[A-Z_]*_IMAGE=/d' .env
grep '_IMAGE=' "$T/xomtra-$VERSION-images.env" >> .env
rm -rf "$T"
echo "Installing xomtra $VERSION in $PWD"
docker compose up -d
docker compose exec admin xomtra-admin setup-link
)
```

The archive and `xomtra-<version>-images.env` must both be listed in `SHA256SUMS` and
both lines must end in `OK`; otherwise, or when a download fails, the block stops before
it changes anything. It also stops when xomtra is already installed on the machine (then
use the upgrade below) or when the Docker volumes of an earlier installation are still
there (restore them with [backup.md](backup.md#restore-a-cold-backup) or delete them
with [uninstall.md](uninstall.md)). If the first start fails, fix the cause (network,
disk) and paste the install block again; it unpacks over `~/xomtra` and keeps `.env`. If
it then says that xomtra is already installed (the containers were created before the
failure), paste the upgrade block below instead: it finds the unfinished installation
and starts it. The stack is in
`~/xomtra/deploy/compose` (the directory `xomtra/deploy/compose` of the release tag);
the commands below find it themselves, so you do not have to `cd` there (to find it
yourself, see [Find the stack directory](#find-the-stack-directory)). The block
installs the version written in it; the latest one is on the
[releases page](https://github.com/xomtra/xomtra/releases). The images are pinned
with the release's `xomtra-<version>-images.env` (lines `XOMTRA_*_IMAGE=` in `.env`);
to also check the signatures of the images, see
[releasing.md](../releasing.md#installing-a-release).

`docker compose up -d` returns once the admin GUI is up (it waits for the databases,
which takes a minute or two on the first start); the last command then prints the
one-time setup link for step 3.

On the first start the service `secrets-init`:

- generates every internal password and key into the Docker volume `secrets` (each
  service gets a file with only the values it needs, readable only by its user);
- finds this machine's address in the LAN; the admin GUI is then at
  `https://<that address>/admin/` (the local access mode, LAN only). Open it the first
  time through the setup link (step 3).

Later starts keep everything; a new version only adds keys it introduces.

## 2. Address (optional)

Without settings xomtra uses this machine's LAN address (`https://192.168.1.20/`).
Reserve that address in your router so that DHCP does not change it.

If you want a name instead (`https://xomtra.home.arpa/`), do this before you open the
setup link and connect clients. Replace `xomtra.home.arpa` in the block with your name
(the only thing to change) and run it; it restarts the stack and prints a new setup
link:

```bash
(
set -eu
D=$(docker ps -a --filter label=com.docker.compose.project=xomtra \
  --format '{{.Label "com.docker.compose.project.working_dir"}}' | head -n 1)
case "$D" in */xomtra/deploy/compose) ;; *) echo "No xomtra installation found" >&2; exit 1;; esac
cd "$D"
sed -i '/^XOMTRA_LOCAL_HOST=/d' .env
echo 'XOMTRA_LOCAL_HOST=xomtra.home.arpa' >> .env
docker compose up -d --force-recreate
docker compose exec admin xomtra-admin setup-link
)
```

The name only has to resolve to this machine on the clients (browser, Claude Desktop,
Claude Code), e.g. a DNS record in your router or Pi-hole; the server itself does not
look it up, and no public DNS or internet access is needed. xomtra then answers only
under that name, not under the IP address. You can change it later the same way; then
the clients' URL (MCP endpoint, bookmarks) has to be updated.

## 3. Connect Home Assistant

The installation ends with the one-time setup link:

```text
Finish the setup of xomtra in a browser on your network:

    https://192.168.1.20/admin/setup?code=ABCD-EFGH-IJKL-MNOP-QRST-UVWX-YZ23-4567
```

The link works **once**, for 24 hours (ADR 098). Print a new one at any time, from any
directory:

```bash
docker exec xomtra-admin-1 xomtra-admin setup-link
```

One is also in the log of the admin container (`docker logs xomtra-admin-1`) after
every start until Home Assistant is connected.

Open it in a browser in your LAN. The browser warns about the certificate (xomtra uses
its own certificate authority in the LAN, see [local access](local-access.md#2-trust-the-servers-certificate));
continue to the page. Enter:

- **Home Assistant URL** as this machine reaches it, e.g. `http://192.168.1.10:8123`;
- a **long-lived access token** of a user for xomtra. In Home Assistant create a user
  **without administrator rights** (xomtra needs none to read the history and refuses
  the token of an administrator), sign in as that user, open its profile →
  Security → Long-lived access tokens → Create token. Preferably turn on two-factor
  authentication for this user too (Security → Multi-factor authentication modules):
  the token keeps working, and the password alone no longer signs in to Home Assistant.
  It also works without 2FA: xomtra only uses this user's token and never signs in as
  it, so `XOMTRA_HA_REQUIRE_MFA` does not apply to it (that setting is about the people
  who sign in, step 4).

xomtra checks the connection before it saves it; the token is stored encrypted in its
database, not in a file. The code stops working once Home Assistant is connected. The
live stream and the history import start right away (within 15 seconds).

## 4. Sign in and connect Claude

Open `https://<address>/admin/` and sign in with your **Home Assistant administrator**
account. The account needs **two-factor authentication** in Home Assistant (profile →
Security → Multi-factor authentication modules, e.g. an authenticator app); without it
the sign-in is refused with a hint: turn on 2FA, or (a security risk) use the block
below. Then continue with [local access](local-access.md#3-issue-a-token): issue a
personal token and connect Claude Desktop, Claude Code or another MCP client.

> **Security risk: only if you cannot use two-factor authentication.** The block below
> lets every Home Assistant account with access to xomtra sign in to the admin GUI and
> the Claude connector with a password alone. Whoever learns the password of a Home
> Assistant administrator then manages xomtra, its Home Assistant connection and its
> tokens. Prefer turning on 2FA in Home Assistant.
>
> ```bash
> (
> set -eu
> D=$(docker ps -a --filter label=com.docker.compose.project=xomtra \
>   --format '{{.Label "com.docker.compose.project.working_dir"}}' | head -n 1)
> case "$D" in */xomtra/deploy/compose) ;; *) echo "No xomtra installation found" >&2; exit 1;; esac
> cd "$D"
> sed -i '/^XOMTRA_HA_REQUIRE_MFA=/d' .env
> [ -z "$(tail -c 1 .env)" ] || echo >> .env
> echo 'XOMTRA_HA_REQUIRE_MFA=false' >> .env
> docker compose up -d --force-recreate
> )
> ```
>
> To require 2FA again, run the same block with `true` instead of `false`.

To change the Home Assistant URL or token later: Overview → "Change the Home Assistant
URL or token" (signed-in administrators only). The live stream picks up a new token
after `docker compose restart ingest-stream`.

## Optional settings (.env)

Every setting has a default. To change one, add it to `.env` in the
[stack directory](#find-the-stack-directory) (`.env.example` there lists all of them),
for example:

| Setting | Default | When to change it |
| --- | --- | --- |
| `XOMTRA_LOCAL_HOST` | the LAN address found at start | a DNS name (`xomtra.home.arpa`), or the address changes (DHCP) |
| `ADMIN_CIDR` | private ranges without 172.16.0.0/12 | limit the admin GUI to your admin machine's network; in the public mode always |
| `LAN_CIDR` | private ranges without 172.16.0.0/12 | limit who may use the MCP endpoint |
| `XOMTRA_HA_URL`, `XOMTRA_HA_TOKEN` | entered in the admin GUI | non-interactive install (they win over the GUI) |
| `XOMTRA_HA_REQUIRE_MFA` | `true` | **security risk**, see [step 4](#4-sign-in-and-connect-claude): `false` lets HA accounts without two-factor authentication sign in |
| `XOMTRA_HTTPS_BIND` | `0.0.0.0` | an IPv4 address of the host (for example the VM's DMZ address), not an IPv6 address such as `::`; see below |
| `XOMTRA_TIMEZONE` | the time zone of the connected Home Assistant | another time zone than Home Assistant's (an IANA name such as `Europe/Prague`) |

In the public mode ([Claude connector](claude-connector.md)), set `ADMIN_CIDR` to your
admin machine's network only, for example `ADMIN_CIDR=192.168.1.0/24`. If your LAN uses
addresses from 172.16.0.0/12, add its range to `LAN_CIDR` and `ADMIN_CIDR`.

Caddy decides `ADMIN_CIDR` and `LAN_CIDR` by the address a connection comes from. Some
connections come from a Docker address instead of the client's:

- connections from the Docker host itself (for example `curl https://localhost/admin/`)
  come from the gateway of xomtra's Docker network, and connections from other
  containers on the host from their own network. With the default ranges they are
  refused, unless those networks lie in 192.168.0.0/16 (see below);
- connections over IPv6, if `XOMTRA_HTTPS_BIND` is an IPv6 address such as `::`, come
  from the gateway of xomtra's Docker network: the networks of the
  stack are IPv4 only, so Docker forwards IPv6 through its proxy. Keep the default
  `0.0.0.0` (or another IPv4 address); Docker then does not listen on IPv6 at all.

By default, Docker takes its networks from 172.17-172.31 first, then from 192.168.0.0/16. On a host
with many Docker networks, check that xomtra's networks are outside `ADMIN_CIDR` and
`LAN_CIDR`, or narrow both to your LAN:

```sh
docker network ls -q --filter label=com.docker.compose.project=xomtra \
  | xargs -r docker network inspect --format '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} {{end}}'
```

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

Stored results are not recomputed when the time zone changes: every finding and run
record keeps the zone it was computed in (`time_zone` in `catalog.finding`,
`catalog.finding_weekly` and `catalog.analysis_run`). Where it differs from the current
zone, `get_findings` and `get_weekly_summary` return it as `computed_in_time_zone` and
the admin GUI shows it on *Findings*; the next nightly run computes the findings in the
current zone. Results of earlier versions have no zone.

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

### Find the stack directory

`.env` and every `docker compose` command belong to the directory the running
installation was started from. That is `~/xomtra/deploy/compose` of the user who ran
the install block, but not always: another user (root's `~` is `/root`), a moved or
restored installation. Ask Docker instead of guessing:

```bash
docker ps --filter label=com.docker.compose.project=xomtra \
  --format '{{.Label "com.docker.compose.project.working_dir"}}' | sort -u
```

It should print one directory, that of the running containers; `cd` there before you
edit `.env` or run `docker compose`. Do not guess when it prints two or more: then
`docker compose` was already run in another copy and some containers come from it.
`docker ps --filter label=com.docker.compose.project=xomtra --format '{{.Names}}\t{{.Image}}\t{{.Label "com.docker.compose.project.working_dir"}}'`
shows which; run the [upgrade](#upgrade) or `docker compose up -d` in the copy of the
version you want and move the other copy away. Nothing printed: xomtra is not running
(`docker ps -a` with the same options also lists stopped containers).
Never run `docker compose` in another copy of xomtra on the same machine, such as the
unpacked archive of an older release: it uses the same project name `xomtra`, so
`docker compose up` there replaces the running containers with that copy's versions
and settings. Move or delete old copies. The blocks in these guides find the directory
themselves.

## Access from the internet (optional)

Only for claude.ai, Grok and other AI platforms on the web and on the phone. It replaces
the local access and needs your own domain at Cloudflare and a port forward; it is
switched in `.env`, not in the admin GUI. With the Home Assistant sign-in personal tokens
keep working, also from the internet; with Entra ID they stop working and only Claude's
IP ranges reach `/mcp`. Step by step:
[Claude connector](claude-connector.md).

## Disk space

Measured on one home with about 850,000 state changes a day, the lake grew by 60–100 MB
a day (bronze and silver together), roughly 1 GB per two weeks; a year of state history
(the default retention) then needs about 25–40 GB, plus the images (about 2 GB) and any backups you keep
on the same disk. The Overview of the admin GUI shows the free space of the disk with
the data volumes and warns below 10 %.

SeaweedFS, which stores the lake, adds space in volumes of 1 GB and refuses to write
when it cannot create a new one: this can happen while several GB look free. xomtra
then stops collecting; Home Assistant keeps its own history only for its recorder
retention (10 days by default), so free space within that time. What to do:
[Troubleshooting](troubleshooting.md#memory-and-disk).

## Backups

Back up the Docker volumes `secrets` (passwords and keys), `postgres-data` (catalog,
tokens, settings, the Home Assistant connection), `seaweedfs-data` (the lake) and
`caddy-data` (the local CA), and `.env` if you have one. Without the volume `secrets`
the databases and the stored Home Assistant token cannot be opened. A snapshot of the
whole virtual machine is the simplest robust backup; a cold backup (stack stopped for a
few minutes) and a hot backup (Postgres dump first, then the lake files through S3),
each with its restore, are in [backup.md](backup.md).

## Upgrade

An installation from 0.13.1 or older may have the old default line
`LAN_CIDR=10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 fc00::/7` in `.env` (the install wrote
it from `.env.example`). Unless your LAN uses addresses from 172.16.0.0/12, remove
`172.16.0.0/12` from that line, as the new default does.

Read the upgrade notes of the versions between yours and the new one in the
[CHANGELOG](https://github.com/xomtra/xomtra/blob/main/CHANGELOG.md). Then back up
with the cold backup ([backup.md](backup.md#cold-backup-simplest); copy-paste, it
finds the installation itself, stops the stack for a few minutes and starts it again):

```bash
(
set -eu
D=$(docker ps -a --filter label=com.docker.compose.project=xomtra \
  --format '{{.Label "com.docker.compose.project.working_dir"}}' | head -n 1)
case "$D" in */xomtra/deploy/compose) ;; *) echo "No xomtra installation found" >&2; exit 1;; esac
cd "$D"
# packed with the stack's own Postgres image: nothing is downloaded
P=$(docker compose ps -aq postgres)
[ -n "$P" ] || { echo "No postgres container: start xomtra first (docker compose up -d in $D)" >&2; exit 1; }
I=$(docker inspect --format '{{.Image}}' "$P")
B="$HOME/xomtra-backup/$(date +%F-%H%M)"
mkdir -p "$B"
chmod 700 "$HOME/xomtra-backup" "$B"
# stop again first: after Ctrl+C Docker may still be stopping a service that looks up
trap 'docker compose stop || true; docker compose up -d' EXIT
trap 'exit 130' INT TERM HUP
docker compose stop
for v in secrets postgres-data seaweedfs-data caddy-data; do
  docker run --rm --network none --entrypoint sh -v "xomtra_$v":/v:ro -v "$B":/b "$I" \
    -c "umask 077 && tar czf /b/$v.tgz -C /v ."
done
[ ! -f .env ] || cp -p .env "$B/"
ls -lh "$B"
echo "Backup in $B (it holds every key: keep it like a password)"
)
```

Then copy this block into a terminal on the server, from any directory. It finds the
installation, finds the latest version, downloads and checks it, keeps a copy of your
`.env` (`.env.bak-<date>`), unpacks the release over the old one (your `.env` and the
Docker volumes stay), replaces the image pins in `.env` with those of the new release,
pulls the images and starts them:

```bash
(
set -eu
D=$(docker ps -a --filter label=com.docker.compose.project=xomtra \
  --format '{{.Label "com.docker.compose.project.working_dir"}}' | head -n 1)
case "$D" in */xomtra/deploy/compose) ;; *) echo "No xomtra installation found" >&2; exit 1;; esac
VERSION=$(curl -fsSLo /dev/null -w '%{url_effective}' https://github.com/xomtra/xomtra/releases/latest | sed 's|.*/tag/v||')
echo "$VERSION" | grep -Eqx '[0-9]+\.[0-9]+\.[0-9]+' || { echo "Could not find the latest version" >&2; exit 1; }
echo "Upgrading xomtra in $D to $VERSION"
T=$(mktemp -d)
for f in SHA256SUMS "xomtra-$VERSION-compose.tar.gz" "xomtra-$VERSION-images.env"; do
  curl -fsSL -o "$T/$f" "https://github.com/xomtra/xomtra/releases/download/v$VERSION/$f"
done
(cd "$T" && grep -E "  xomtra-$VERSION-(compose\.tar\.gz|images\.env)\$" SHA256SUMS > sums \
  && [ "$(wc -l < sums)" -eq 2 ] && sha256sum -c sums)
cd "$D"
CUR=$(grep -o 'xomtra-mcp:[0-9][0-9.]*' .env 2>/dev/null | head -n 1 | cut -d: -f2 || true)
if [ -n "$CUR" ] && [ "$(echo "$CUR $VERSION" | xargs -n 1 | sort -V | tail -n 1)" != "$VERSION" ]; then
  echo "Installed $CUR is newer than $VERSION; nothing changed" >&2; exit 1
fi
touch .env && chmod 600 .env
cp -p .env ".env.bak-$(date +%Y%m%d-%H%M%S)"
tar -xzf "$T/xomtra-$VERSION-compose.tar.gz" -C "$D/../../.."
sed -i '/^XOMTRA_[A-Z_]*_IMAGE=/d' .env
grep '_IMAGE=' "$T/xomtra-$VERSION-images.env" >> .env
rm -rf "$T"
docker compose pull --quiet
docker compose up -d
docker compose ps --format 'table {{.Service}}\t{{.Image}}\t{{.Status}}'
OLD=$(docker compose ps --format '{{.Service}} {{.Image}}' | grep ' ghcr.io/xomtra/' | grep -Ev ":$VERSION(@|\$)" || true)
if [ -n "$OLD" ]; then echo "ERROR: still on an old image:" >&2; echo "$OLD" >&2; exit 1; fi
BAD=$(docker compose ps -a --format '{{.Service}} {{.State}} {{.ExitCode}}' \
  | awk '$2 != "running" && !($2 == "exited" && $3 == "0")')
if [ -n "$BAD" ]; then echo "ERROR: not running (see docker compose logs):" >&2; echo "$BAD" >&2; exit 1; fi
echo "OK: xomtra $VERSION runs in $D"
)
```

At the end it lists every running service with its image, checks that each xomtra
service (`ghcr.io/xomtra/…`) has the image of the new version (`postgres` and
`seaweedfs` keep their own images) and that every service is running, except one-shot
services such as `migrate` that have ended with exit code 0. It ends with
`OK: xomtra <version> runs in …`, or with `ERROR` and the services concerned; then see
`docker compose logs <service>` in the printed directory. The block never goes back to an older
version: when the installed version is newer than the latest release, it stops without
a change. The block can be pasted again: when a
download, `docker compose pull` or the start fails, fix the cause (network, disk) and
run it again; it unpacks and pins the same release once more. To go back to the old
version instead, see [Schema versions and going back](#schema-versions-and-going-back).

The block always replaces the lines `XOMTRA_*_IMAGE=` in `.env` with the pins of the new
release, also lines you set on purpose. The copies `.env.bak-<date>` are readable only
by you (mode 0600, like `.env`); they may hold the Home Assistant token if you set
`XOMTRA_HA_TOKEN`, so delete old ones once the new version runs.

With a clone instead of the archive: `git fetch --tags && git checkout v<new version>`
in it, then `docker compose up -d`.

### Free space after the upgrade

Every upgrade downloads a new set of images (about 1 GB) and the old ones stay, and
every cold backup in `~/xomtra-backup` holds the whole lake. Once the new version runs,
remove what is no longer needed. `docker image prune -a` deletes every image that no
container uses, also those of other projects on the machine; on a machine shared with
other projects remove the old `ghcr.io/xomtra/…` images one by one instead
(`docker image ls`, `docker image rm`). It asks before deleting:

```bash
docker image prune -a
ls -lh ~/xomtra-backup
df -h /
```

Going back to the old version pulls its images again. Keep the backup from before the
upgrade until you are sure the new version works, then
move it off the server, or delete it once you have a copy elsewhere
(`rm -rf ~/xomtra-backup/<date>`).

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
