# Uninstall the Docker Compose installation

How to remove xomtra installed with [Docker Compose](docker.md) completely: the server,
its data and images, the clients' extension and certificate, and the token in Home
Assistant. xomtra never changed anything in Home Assistant itself, so nothing else has
to be undone there. (The Home Assistant add-on is removed in Home Assistant: Settings →
Add-ons → xomtra → Uninstall.)

> **This cannot be undone.** Deleting everything (step 2) deletes the history collected by xomtra (the lake),
> its catalog and settings, the issued tokens, the internal passwords and keys (volume
> `secrets`) and the local certificate authority (volume `caddy-data`). Without the
> volume `secrets` a backup of the databases cannot be opened, and a new installation
> creates a new CA, so clients have to trust it again. Home Assistant keeps its own
> history; only xomtra's copy is deleted. If you might come back, make the backup in
> step 1 first.

Run the blocks on the server, from any directory: each finds the installation itself.

## 1. Back up (optional)

The cold backup from [backup.md](backup.md#cold-backup-simplest): it stops the stack,
packs the volumes `secrets`, `postgres-data`, `seaweedfs-data`, `caddy-data` and
`.env` into `~/xomtra-backup/<date>` and starts the stack again (also when the backup
fails). The other volumes (`caddy-config`, `mcp-data`, `ingest-data`) hold only Caddy's
autosaved config, temporary query files and Dagster logs, which a new installation
recreates ([backup.md](backup.md#what-to-back-up)).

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
mkdir -p "$B" && chmod 700 "$HOME/xomtra-backup" "$B"
trap 'docker compose up -d' EXIT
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

The archive `secrets.tgz` contains every internal password and key, and `.env` may
contain the Home Assistant token: keep the backup like a password, not in a shared
folder. The backup uses only the images of the installation and needs no network. To restore it later,
see [backup.md](backup.md#restore-a-cold-backup).

## 2. Remove the server

**Only stop it, keep the data.** If you may come back, stop xomtra instead of deleting
it. It no longer runs (not even after a reboot), and its data stay in the Docker volumes;
`docker compose up -d` in the printed directory, or the [upgrade](docker.md#upgrade),
starts it again:

```bash
(
set -eu
D=$(docker ps -a --filter label=com.docker.compose.project=xomtra \
  --format '{{.Label "com.docker.compose.project.working_dir"}}' | head -n 1)
case "$D" in */xomtra/deploy/compose) ;; *) echo "No xomtra installation found" >&2; exit 1;; esac
cd "$D"
docker compose stop
echo "xomtra is stopped; its data stay in the Docker volumes and $D."
echo "Start it again with: cd $D && docker compose up -d"
)
```

**Delete everything.** The block lists the volumes it deletes and asks you to type
`DELETE`; anything else stops it without a change. It then deletes the containers, the
networks, the volumes of the project `xomtra` (`secrets`, `postgres-data`,
`seaweedfs-data`, `caddy-data`, `caddy-config`, `mcp-data`, `ingest-data`, in Docker
named `xomtra_…`), the images it used (`ghcr.io/xomtra/xomtra-*`, `postgres`,
`chrislusf/seaweedfs`; one that another container still uses is kept, and Docker says
so), the directory `xomtra` of the installation with `.env` and its copies, and the dangling
image layers of the whole machine (`docker image prune -f`). It ends with `Volumes left: 0`.

```bash
(
set -eu
D=$(docker ps -a --filter label=com.docker.compose.project=xomtra \
  --format '{{.Label "com.docker.compose.project.working_dir"}}' | head -n 1)
case "$D" in */xomtra/deploy/compose) ;; *) echo "No xomtra installation found" >&2; exit 1;; esac
R=$(cd "$D/../.." && pwd)
case "$R" in /|"$HOME") echo "Refusing to delete $R" >&2; exit 1;; */xomtra) ;; *) exit 1;; esac
[ -f "$D/compose.yaml" ] || { echo "No compose.yaml in $D" >&2; exit 1; }
echo "This deletes xomtra in $R with ALL its data (history, settings, tokens, keys):"
docker volume ls -q --filter label=com.docker.compose.project=xomtra
# drop what the paste left in the terminal (a trailing empty line would answer the prompt)
while IFS= read -r -t 1 _ < /dev/tty; do :; done 2>/dev/null
printf 'This cannot be undone. Type DELETE to continue: '
read -r answer < /dev/tty
[ "$answer" = DELETE ] || { echo "Nothing deleted."; exit 1; }
cd "$D"
docker compose down -v --rmi all --remove-orphans
cd /
rm -rf "$R"
docker image prune -f
echo "Done. Volumes left: $(docker volume ls -q --filter label=com.docker.compose.project=xomtra | wc -l)"
)
```

A backup in `~/xomtra-backup` stays; delete it yourself once you do not need it. An
installation made with an older guide may have left the downloaded `xomtra-*-compose.tar.gz`,
`xomtra-*-images.env` and `SHA256SUMS` next to the directory `xomtra`; delete them too.
If you verified images with cosign in its container, remove that image with
`docker image rm $(docker images -q ghcr.io/sigstore/cosign/cosign)`.

If you reserved an address or added a DNS name (`XOMTRA_LOCAL_HOST`) in your router or
DNS server for xomtra, remove that entry too.

## 3. Clients

On every computer that used xomtra:

- **Claude Desktop:** Settings → Extensions → the extension from the admin GUI
  (shown as xomtra) → Uninstall. Delete the downloaded `xomtra.mcpb`.
- **Claude Code:** the server may have any name you gave it in `claude mcp add`. Find
  the one with the address of your server, then remove it by that name:

  ```bash
  claude mcp list                  # find the server with https://<local-host>/mcp
  claude mcp remove <name>         # add -s user or -s project if you added it with that scope
  ```

  Remove `NODE_EXTRA_CA_CERTS` from your shell profile if you set it for xomtra.
- **Other MCP clients:** delete the entry with the address of your server
  (`https://<local-host>/mcp`) from their configuration, whatever its name.
- **The CA certificate**, if you added it to the computer's trust store
  ([local access, step 2](local-access.md#2-trust-the-servers-certificate)). The
  certificate is named `xomtra local CA - <year> ECC Root`. Remove only this one:

  ```bash
  # macOS: show the SHA-1 hash of the certificate, then delete it by that hash
  security find-certificate -a -c "xomtra local CA" -Z /Library/Keychains/System.keychain \
    | grep -E 'SHA-1|"labl"'
  sudo security delete-certificate -Z <sha1-hash> /Library/Keychains/System.keychain
  # Windows (PowerShell as administrator): show it, then delete it by its hash
  certutil -store Root "xomtra local CA"
  certutil -delstore Root <cert-hash>
  # Debian/Ubuntu
  sudo rm /usr/local/share/ca-certificates/xomtra-ca.crt
  sudo update-ca-certificates --fresh
  ```

  Browsers with their own certificate store (Firefox) keep an imported CA in their
  settings (Privacy & Security → Certificates → View Certificates → Authorities).
  Delete the downloaded `xomtra-ca.crt` as well. If you only used
  `NODE_EXTRA_CA_CERTS` or the certificate in the extension, there is nothing to
  remove from the system.

## 4. Home Assistant

- **Token of xomtra:** sign in to Home Assistant as the user whose long-lived access
  token you entered during the setup, open its profile → Security → Long-lived access
  tokens and delete the token for xomtra. Until you do, the token stays valid even
  though xomtra is gone.
- **User for xomtra:** if you created a user only for xomtra, delete it in Settings →
  People → Users.
- Sign-in with your Home Assistant account leaves nothing to delete: xomtra revokes the
  Home Assistant token right after the sign-in ([ha-login.md](ha-login.md)).

## 5. Public setup (external Claude connector)

If xomtra ran in the public mode ([claude-connector.md](claude-connector.md)):

- remove the connector in claude.ai (Settings → Connectors);
- delete the port forward of 443 to the server in your router and the DNS record of
  `<public-host>`;
- if you used Entra ID: delete the app registration in the Entra admin center
  ([entra-app-registration.md](entra-app-registration.md)), which also invalidates its
  client secret.
