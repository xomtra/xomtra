# Back up and restore the Docker Compose installation

How to back up xomtra installed with [Docker Compose](docker.md) and how to restore it,
on the same machine or on a new one. (The Home Assistant add-on is backed up by Home
Assistant, without the lake: see [the add-on](home-assistant-addon.md#back-up-and-restore).)
CI restores a backup with the blocks of this page on every pull request
([releasing.md](../releasing.md#the-restore-test)).

## What to back up

| Docker volume | Content | Needed |
| --- | --- | --- |
| `xomtra_secrets` | every internal password and key; `XOMTRA_SETTINGS_KEY` decrypts the stored Home Assistant token | **yes**: without it the databases and the Home Assistant connection cannot be opened |
| `xomtra_postgres-data` | Postgres: the DuckLake catalog (database `ducklake`: which Parquet files make up which table and snapshot), tokens, sessions, settings, answer sets, the Home Assistant connection and the audit (`audit`), Dagster runs (`dagster`), SQLMesh state (`sqlmesh`) | **yes** |
| `xomtra_seaweedfs-data` | the lake: Parquet data files and delete files in SeaweedFS (S3) | **yes**: the history |
| `xomtra_caddy-data` | Caddy's local certificate authority and certificates | yes, unless you want clients to trust a new CA |
| `.env` in `deploy/compose` | your settings, if you have one (may hold the Home Assistant token) | yes |
| `xomtra_caddy-config`, `xomtra_mcp-data`, `xomtra_ingest-data` | Caddy's autosaved config, temporary query files, Dagster logs | no |

All data rows are in the lake; Postgres holds no Home Assistant data except the audit of
tool calls. Data inlining is off (`DATA_INLINING_ROW_LIMIT 0`), so the catalog holds no
rows either.

## Why the order matters

The two parts belong together. The catalog in Postgres lists the Parquet files of every
table; the files are in SeaweedFS. DuckLake never changes a Parquet file: inserts,
deletes (as delete files), compaction (`merge_adjacent_files`) and rewrites
(`rewrite_data_files`) always write new files. Old files are deleted only by the daily
job `retention_daily` (03:30 in the effective time zone: Home Assistant's unless set otherwise, see [docker.md](docker.md#optional-settings-env)), and only files that
no snapshot still uses (snapshots are kept for 7 days) and that the previous run
scheduled for deletion (at least 12 hours earlier). The same job deletes files that no catalog entry
knows (orphans of aborted writes) once they are older than 7 days.

So a backup taken while xomtra runs is consistent when:

1. **the catalog is dumped first and the files are copied afterwards.** The copy then
   has every file the dumped catalog needs, plus perhaps a few newer ones that the
   restored catalog does not know (orphans; maintenance deletes them 7 days after the
   restore). The other way round the catalog lists files that are missing in the copy
   and queries of the affected tables fail;
2. **both parts are taken in one go,** at a time when `retention_daily` does not run
   (not around 03:30). Even if it does, a file the current data in the dump needs is
   deleted at the earliest 7 days after it stopped being used, and a file of an older
   snapshot 12 hours after that snapshot expired, so a backup finished within a few
   hours is safe.

Copy the lake through its S3 interface (below), not the files of the running
SeaweedFS volume: SeaweedFS keeps its own index and metadata next to the data, and a
copy of them taken while it writes can be torn. A copy of the volume is fine when the
stack is stopped (cold backup).

A snapshot of the whole virtual machine or disk (Proxmox Backup Server with the QEMU
guest agent, an LVM or ZFS snapshot) takes all volumes at one moment and is also
consistent; after a restore Postgres recovers like after a power cut.

## Cold backup (simplest)

Stop the stack for the time of the copy (minutes), copy the volumes, start it again.
Nothing is lost: after the start the live stream fills the gap from the Home Assistant
history (catch-up, up to 10 days), and the hourly ingest picks up the statistics.

Copy the block into a terminal on the server, from any directory: it finds the
installation, stops it, packs the four volumes and `.env` into
`~/xomtra-backup/<date>` (the directory is yours with mode 0700; the archives are written
by root with mode 0600, so the restore below and `sudo` can read them) and starts it again, also when a step
fails.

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

### Restore a cold backup

On the same version of xomtra as the backup (upgrade afterwards). On a new machine
download and unpack that release first with the block of [Docker Compose, step 1](docker.md#1-install),
its `VERSION=` set to the version of the backup and without its last two `docker compose`
lines, so that it does not start. On the same machine keep the stack directory: in it remove the old stack with
`docker compose down -v` (this deletes its volumes, so check first that the backup is complete).
An installation moved from hammond has volumes that this command leaves: list what is left with
`docker volume ls -q | grep '^xomtra_'` and delete each with `docker volume rm <name>`.

Put the name of the backup in place of `<date>`; if the stack is not in
`~/xomtra/deploy/compose`, change `D` too. The block refuses to write over existing data,
keeps a present `.env` as `.env.before-restore-…` (it stays in use if the backup has none)
and starts xomtra at the end:

```bash
(
set -eu
B="$HOME/xomtra-backup/<date>"   # the backup to restore
D="$HOME/xomtra/deploy/compose"  # the stack directory
[ -f "$B/postgres-data.tgz" ] || { echo "No cold backup in $B" >&2; exit 1; }
for v in secrets seaweedfs-data caddy-data; do
  [ -f "$B/$v.tgz" ] || { echo "The backup in $B is not complete: no $v.tgz" >&2; exit 1; }
done
V=$(docker volume ls -q)         # by name: not every volume has the label of Compose
if printf '%s\n' "$V" | grep -q '^xomtra_'; then
  echo "Data of an xomtra are still here (docker volume ls); delete them first, see above" >&2; exit 1
fi
cd "$D"
[ ! -f .env ] || cp .env "$(mktemp .env.before-restore-XXXXXX)"  # the present settings, if any
if [ -f "$B/.env" ]; then
  cp -p "$B/.env" .
  chmod 600 .env
fi
docker compose create                    # creates the containers and empty volumes
I=$(docker inspect --format '{{.Image}}' "$(docker compose ps -aq postgres)")
for v in secrets postgres-data seaweedfs-data caddy-data; do
  docker run --rm --network none --entrypoint tar -v "xomtra_$v":/v -v "$B":/b:ro "$I" \
    xzf "/b/$v.tgz" -C /v
done
docker compose up -d
)
```

## Hot backup (xomtra keeps running)

The order is fixed: the other databases, then the catalog `ducklake`, then the lake
files, then the keys. The databases other than `ducklake` go first because a state that
is older than the lake is safe: SQLMesh and the ingest only redo an interval they do
not know is done, and every run is idempotent. The lake is copied with
[rclone](https://rclone.org) in its official container, over the internal network of
the stack, with the S3 keys from the volume `secrets`.

Copy the block into a terminal on the server, from any directory (if you changed
`S3_BUCKET` in `.env`, use that name instead of `xomtra` in `lake:xomtra`). The backup is
in `~/xomtra-backup/<date>`, readable only by you and root; it is complete only when the
last line says so:

```bash
(
set -eu
umask 077
D=$(docker ps -a --filter label=com.docker.compose.project=xomtra \
  --format '{{.Label "com.docker.compose.project.working_dir"}}' | head -n 1)
case "$D" in */xomtra/deploy/compose) ;; *) echo "No xomtra installation found" >&2; exit 1;; esac
cd "$D"
I=$(docker inspect --format '{{.Image}}' "$(docker compose ps -aq postgres)")  # packs the keys
B="$HOME/xomtra-backup/$(date +%F-%H%M)"
mkdir -p "$B/lake"
chmod 700 "$HOME/xomtra-backup" "$B"
RCLONE=rclone/rclone:1.71.2@sha256:3103526c506266a9ecdf064efe99bf3677d92ef6407af124d8c56b4f49cbaa51
lake_rclone() {   # lake_rclone <rclone arguments>: rclone with the lake as "lake:"
  docker run --rm --network xomtra_backend -v xomtra_secrets:/secrets:ro -v "$B/lake":/backup \
    -e RCLONE_CONFIG_LAKE_TYPE=s3 -e RCLONE_CONFIG_LAKE_PROVIDER=SeaweedFS \
    -e RCLONE_CONFIG_LAKE_ENDPOINT=http://seaweedfs:8333 \
    --entrypoint sh "$RCLONE" -c '. /secrets/seaweedfs.env &&
      export RCLONE_CONFIG_LAKE_ACCESS_KEY_ID="$S3_ACCESS_KEY" RCLONE_CONFIG_LAKE_SECRET_ACCESS_KEY="$S3_SECRET_KEY" &&
      exec rclone "$@"' rclone "$@"
}

# 1. roles, then every database, the catalog "ducklake" last
docker compose exec -T postgres pg_dumpall -U postgres --globals-only > "$B/globals.sql"
DBS=$(docker compose exec -T postgres psql -U postgres -Atc \
  "SELECT datname FROM pg_database WHERE NOT datistemplate AND datname NOT IN ('postgres', 'ducklake')")
for db in $DBS ducklake; do
  docker compose exec -T postgres pg_dump -U postgres -Fc "$db" > "$B/$db.dump"
done
# 2. then the lake files
lake_rclone sync lake:xomtra /backup
# 3. the keys and the local CA (they change only at start or on a certificate renewal)
for v in secrets caddy-data; do
  docker run --rm --network none --entrypoint sh -v "xomtra_$v":/v:ro -v "$B":/b "$I" \
    -c "umask 077 && tar czf /b/$v.tgz -C /v ."
done
[ ! -f .env ] || cp -p .env "$B/"   # if you have one
# 4. last, the sizes and names of all files: the restore refuses a backup that differs
L=$(cd "$B" && find . -type f ! -name CONTENTS -printf '%s %p\n' | LC_ALL=C sort)
printf '%s\n' "$L" > "$B/CONTENTS"
ls -lh "$B"
echo "Backup in $B is complete (it holds every key: keep it like a password)"
)
```

For daily backups run it from cron at a time away from 03:30 and keep several complete
backup directories. Do not let two backups share one lake directory: `rclone sync`
deletes there the files that maintenance deleted in the lake, and the catalog dump of
the older backup still needs them.

### Restore a hot backup

As for the cold backup: the same version of xomtra, on a new machine the unpacked release
without starting it, on the same machine after
`docker compose down -v` and with no volume `xomtra_…` left. Put the name of
the backup in place of `<date>` (and your bucket in place of `xomtra` in `lake:xomtra`, if
you changed `S3_BUCKET`).

The block first compares the backup with its list `CONTENTS` and stops if a file is missing
or has another size. A hot backup made with an older guide has no list. If you are sure that
it is complete, make the list in the directory of the backup first:

```sh
find . -type f ! -name CONTENTS -printf '%s %p\n' | LC_ALL=C sort > CONTENTS
```

The restore:

```bash
(
set -eu
B="$HOME/xomtra-backup/<date>"   # the backup to restore
D="$HOME/xomtra/deploy/compose"  # the stack directory
[ -f "$B/ducklake.dump" ] || { echo "No hot backup in $B" >&2; exit 1; }
(cd "$B" && find . -type f ! -name CONTENTS -printf '%s %p\n' | LC_ALL=C sort | cmp - CONTENTS) ||
  { echo "The backup in $B is not complete, or has no list CONTENTS (see above)" >&2; exit 1; }
V=$(docker volume ls -q)         # by name: not every volume has the label of Compose
if printf '%s\n' "$V" | grep -q '^xomtra_'; then
  echo "Data of an xomtra are still here (docker volume ls); delete them first, see above" >&2; exit 1
fi
cd "$D"
RCLONE=rclone/rclone:1.71.2@sha256:3103526c506266a9ecdf064efe99bf3677d92ef6407af124d8c56b4f49cbaa51
lake_rclone() {   # lake_rclone <rclone arguments>: rclone with the lake as "lake:"
  docker run --rm --network xomtra_backend -v xomtra_secrets:/secrets:ro -v "$B/lake":/backup:ro \
    -e RCLONE_CONFIG_LAKE_TYPE=s3 -e RCLONE_CONFIG_LAKE_PROVIDER=SeaweedFS \
    -e RCLONE_CONFIG_LAKE_ENDPOINT=http://seaweedfs:8333 \
    --entrypoint sh "$RCLONE" -c '. /secrets/seaweedfs.env &&
      export RCLONE_CONFIG_LAKE_ACCESS_KEY_ID="$S3_ACCESS_KEY" RCLONE_CONFIG_LAKE_SECRET_ACCESS_KEY="$S3_SECRET_KEY" &&
      exec rclone "$@"' rclone "$@"
}

[ ! -f .env ] || cp .env "$(mktemp .env.before-restore-XXXXXX)"  # the present settings, if any
if [ -f "$B/.env" ]; then
  cp -p "$B/.env" .
  chmod 600 .env
fi
docker compose create                    # creates the containers and empty volumes
I=$(docker inspect --format '{{.Image}}' "$(docker compose ps -aq postgres)")
for v in secrets caddy-data; do
  docker run --rm --network none --entrypoint tar -v "xomtra_$v":/v -v "$B":/b:ro "$I" \
    xzf "/b/$v.tgz" -C /v
done
# an empty Postgres and the empty bucket, nothing else yet
docker compose up -d --wait postgres seaweedfs
docker compose run --rm -T seaweedfs-init
# "role "postgres" already exists" is expected
docker compose exec -T postgres psql -q -U postgres < "$B/globals.sql"
for f in "$B"/*.dump; do
  docker compose exec -T postgres pg_restore -U postgres --exit-on-error --create -d postgres < "$f"
done
lake_rclone sync /backup lake:xomtra
docker compose up -d
)
```

## After a restore

- The history ends at the time of the backup. The live stream fills the gap from Home
  Assistant as far back as its recorder still has it (10 days by default); older gaps
  stay.
- Tokens, sign-ins, settings and answer sets are those of the backup; tokens issued
  later no longer work.
- **Access you took away after the backup is back:** a token you revoked or a role you
  lowered since then is valid again as it was. Go through the tokens and the access
  settings in the admin GUI and revoke them again.
- On a new machine with another address set `XOMTRA_LOCAL_HOST` if needed and run
  `docker compose up -d --force-recreate` ([Optional settings](docker.md#optional-settings-env)).
  With `caddy-data` restored the clients keep trusting the server.
- Check the admin GUI: Overview (Home Assistant connected, ingest running) and Catalog.

## Major upgrade of Postgres

The databases run on Postgres 17. A major version (for example 18) cannot open the data
directory of 17, so it is never switched by an ordinary upgrade of xomtra: a release
that moves to a new major version says so in its upgrade notes. That release also adds
a CI job that restores a backup of the old version into the new one, since the
ordinary upgrade jobs keep the Postgres version (ADR 101). The move is a dump and
restore:

1. Take a [hot backup](#hot-backup-xomtra-keeps-running) with the old version.
2. Stop the stack and keep the old volume `postgres-data` as the rollback (rename it, or
   back it up), then remove it so that the new Postgres starts with an empty one.
3. Start the new version and restore as in
   [Restore a hot backup](#restore-a-hot-backup) (globals, then every dump, then the
   lake files); `migrate` then brings the schema to the new version.

The add-on keeps its Postgres in `/data/postgres`; a release of the add-on that moves to
a new major version has to do the dump and restore itself on its first start (built and
tested with that release) and says so in its notes. Exporting and importing the data into a new installation (ADR 093) is the
alternative once it exists.

## Keep the backup safe

`secrets.tgz` contains every internal password and key, `globals.sql` the password
hashes of the database roles, and `.env` may contain the Home Assistant token. The lake
and the databases hold the history of your home. Keep the backup like a password: not
in a shared folder, encrypted if it leaves the machine. Each cold backup also holds the
whole lake: on the server's own disk, keep only the latest one, or the lake may run out
of space ([Disk space](docker.md#disk-space)); but keep the backup from before the last
upgrade, even if it is older, until the new version works. Afterwards
`docker image rm "$RCLONE"` removes the helper image.
