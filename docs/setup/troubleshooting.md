# Troubleshooting and support

Something does not work? Look for it in the table below first. If it is not there, or the
step does not help, open a [bug report](https://github.com/xomtra/xomtra/issues/new/choose)
with the diagnostics and, if asked, the log (see [Asking for help](#asking-for-help)).
Security problems go to private vulnerability reporting, never to a public issue
([SECURITY.md](../../SECURITY.md)).

## Common problems

### Installation and connection

| What you see | Likely cause | What to do |
| --- | --- | --- |
| Admin GUI: *This token belongs to an administrator of Home Assistant*; no new data after an upgrade | xomtra uses only the token of a user without administrator rights | Create such a user and a token for it, and enter the token under Home Assistant > Connection, or in `.env` and restart ([docker.md](docker.md#3-connect-home-assistant)). The gap is filled from Home Assistant's history, 10 days by default |
| Admin GUI: *Home Assistant rejected the access token* | The token is incomplete or was revoked | Create a new long-lived access token in Home Assistant and paste it whole ([docker.md](docker.md#3-connect-home-assistant)) |
| Admin GUI: *This server does not trust the certificate of Home Assistant* | Self-signed certificate, or issued for another name | Use the name the certificate was issued for; plain `http://` only inside a network you trust, as it carries the token unencrypted |
| Admin GUI: Home Assistant *unreachable* (Docker) | The container cannot resolve or reach the address (`homeassistant.local` often does not resolve inside Docker; firewall) | Use the IP address of Home Assistant; `docker compose logs ingest-stream` says `Authenticated to Home Assistant` when it works |
| Add-on: the xomtra panel refuses you | You are not a Home Assistant administrator, or Home Assistant's user list cannot be read | Sign in to Home Assistant as an administrator; otherwise see the add-on log ([home-assistant-addon.md](home-assistant-addon.md#admin-gui-ingress)) |
| Claude does not show xomtra's tools | Wrong MCP address, missing token, or a cloud assistant with a local installation | [local-access.md](local-access.md); claude.ai on the web needs the public mode ([claude-connector.md](claude-connector.md)) |

### Upgrade

| What you see | Likely cause | What to do |
| --- | --- | --- |
| The upgrade block ends with `ERROR` | A service does not run or still has an old image | `docker compose logs <service>` in the directory the block printed; the block can be pasted again |
| `migrate`: *has schema version …, but this version of xomtra knows only up to …* | An older version was started on databases a newer one migrated | There is no downgrade: restore the backup from before the upgrade ([backup.md](backup.md)) |
| `docker compose up` pulls or starts an older version than the one installed | It ran in another copy of xomtra (an older unpacked release, another user's home) with the same project name | Stop it (Ctrl+C) and run it in the directory of the running installation ([Find the stack directory](docker.md#find-the-stack-directory)); move or delete the old copy |
| Services stay on the old version after a manual upgrade | `XOMTRA_*_IMAGE=` lines in `.env` pin the old images | Use the upgrade block ([docker.md](docker.md#upgrade)); it replaces the pins |

### Memory and disk

| What you see | Likely cause | What to do |
| --- | --- | --- |
| The analysis stops, a container restarts (out of memory) | The memory budget of the analysis is larger than the machine allows | Data › Analysis parameters › memory budget ([admin-gui.md](admin-gui.md)); please report it with the diagnostics |
| *Limits of the analysis* on the overview | The window was shortened to fit the memory budget | Expected; the box says what was left out |
| The Data Lake grows fast | Retention, or old snapshots not deleted yet | Overview: *Held by old snapshots*, *Files awaiting deletion*; Data › Retention |
| Little free disk | The disk of the lake | Free space or shorten the retention; the add-on needs an SSD with at least 20 GB free |
| Data stop updating; `ingest-stream` is *unhealthy*, its log shows `HTTP 500` on upload, the log of `seaweedfs` *No writable volumes and no free volumes left* | The disk is too full for SeaweedFS to create a new volume of the lake | Free space (old images and backups: [docker.md](docker.md#free-space-after-the-upgrade)), then `docker compose restart seaweedfs ingest-stream`; the stream catches up from Home Assistant's history (up to its recorder retention). Then make room for growth ([Disk space](docker.md#disk-space)) |

### Analyses

| What you see | Likely cause | What to do |
| --- | --- | --- |
| *The data are not current* at the top of the admin pages, *New data from Home Assistant are not processed* | Compare the cards on the Overview: *Last data state change* old too means nothing arrives (connection to Home Assistant, the stream, the disk above); only *Last processed …* old means the hourly job stops | Connection: Home Assistant › Connection; stream and disk: the rows above; hourly job: the log of `dagster-daemon`, then the diagnostics |
| *The nightly analysis did not run* | The nightly job failed or did not start | *Limits of the analysis* on the Overview, the log of `dagster-daemon`; please report it with the diagnostics |
| No findings | Too little data yet (about the first two weeks), analyses switched off, or low power | Overview; an empty result is a valid result when xomtra has too little evidence |
| A finding is wrong | – | The [feedback form for findings](https://github.com/xomtra/xomtra/issues/new?template=2-analysis-feedback.yml) (mark it as a false alarm); it helps us measure it |
| Times are off by an hour | Time zone | Data › Analysis parameters shows the time zone and where it comes from |

## Asking for help

### 1. Diagnostics

On the **Overview** of the admin GUI, **Download diagnostics** saves
`xomtra-diagnostics-<version>-<date>.json`: versions, memory and disk, settings, whether
Home Assistant is reachable, the state of the Data Lake. It holds no tokens, passwords,
addresses, users or entities ([admin-gui.md](admin-gui.md#diagnostics-adr-114)). If the
GUI does not open (Docker), this block saves the same content as
`xomtra-diagnostics-<date>-<time>.json` in your home directory:

```bash
(
set -eu
D=$(docker ps -a --filter label=com.docker.compose.project=xomtra \
  --format '{{.Label "com.docker.compose.project.working_dir"}}' | head -n 1)
case "$D" in */xomtra/deploy/compose) ;; *) echo "No xomtra installation found" >&2; exit 1;; esac
cd "$D"
F="$HOME/xomtra-diagnostics-$(date +%F-%H%M%S).json"
umask 077
if ! docker compose exec -T admin xomtra-admin diagnostics > "$F.part"; then
  rm -f "$F.part"; echo "ERROR: the diagnostics could not be saved" >&2; exit 1
fi
mv "$F.part" "$F"
echo "Diagnostics in $F"
)
```

### 2. Log (only when asked)

**Docker Compose:** paste this block into a terminal on the server, from any directory.
It saves the log of the last 24 hours to a file only you can read, and on the way
replaces tokens, passwords, keys, e-mail and IP addresses and host names in URLs with
placeholders, numbers the entity IDs (`sensor.e1`, `person.e2`; the same entity keeps
its number within one file) and leaves out the lines of `xomtra.audit` (the audit, which
names users). The replacing works by patterns and cannot catch everything: a password
with spaces keeps its words after the first, entity IDs are recognised by the usual
Home Assistant domains only (a domain of a custom integration stays, and a file name
such as `script.sh` is numbered too, an IPv6 pattern can also replace a `::` in
other text), and names of people, rooms and devices, user names and the IDs of users and
of the Entra tenant stay, as do host names outside URLs.
Read the file before you share it:

```bash
(
set -eu
D=$(docker ps -a --filter label=com.docker.compose.project=xomtra \
  --format '{{.Label "com.docker.compose.project.working_dir"}}' | head -n 1)
case "$D" in */xomtra/deploy/compose) ;; *) echo "No xomtra installation found" >&2; exit 1;; esac
cd "$D"
F="$HOME/xomtra-logs-$(date +%F-%H%M).txt"
set -o pipefail
umask 077
if ! docker compose logs --since 24h --no-color --timestamps 2>&1 \
  | sed -E '/ xomtra\.audit: |"decision": *"/d' \
  | sed -E \
    -e 's/([Bb]earer |BEARER |[Aa]uthorization: *[Bb]asic |AUTHORIZATION: *BASIC )[A-Za-z0-9._~+\/=-]+/\1<token>/g' \
    -e 's/eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*/<jwt>/g' \
    -e 's/xmt_[A-Za-z0-9_-]+/<token>/g' \
    -e 's/(([Pp]assword|PASSWORD|[Pp]asswd|PASSWD|[Ss]ecret|SECRET|[Tt]oken|TOKEN|[Kk]ey|KEY)[A-Za-z_]*["'\'']?[=:] *["'\'']?)[^"'\'' ,&;]+/\1<redacted>/g' \
    -e 's/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/<email>/g' \
    -e 's#([A-Za-z][A-Za-z0-9+.-]*://)[^/ "'\'']+#\1<host>#g' \
    -e 's/([0-9]{1,3}\.){3}[0-9]{1,3}/<ip>/g' \
    -e 's/([0-9a-fA-F]{0,4}:){3,7}[0-9a-fA-F]{1,4}/<ip6>/g' \
    -e 's/[0-9a-fA-F]{0,4}(:[0-9a-fA-F]{1,4})*::([0-9a-fA-F]{1,4}(:[0-9a-fA-F]{1,4})*)?/<ip6>/g' \
  | awk -v re='[^A-Za-z0-9_.](ai_task|air_quality|alarm_control_panel|alert|assist_satellite|automation|binary_sensor|button|calendar|camera|climate|conversation|counter|cover|date|datetime|device_tracker|event|fan|geo_location|group|humidifier|image|image_processing|input_boolean|input_button|input_datetime|input_number|input_select|input_text|lawn_mower|light|lock|media_player|notify|number|person|plant|proximity|remote|scene|schedule|script|select|sensor|siren|stt|sun|switch|tag|text|time|timer|todo|tts|update|vacuum|valve|wake_word|water_heater|weather|zone)[.][a-z0-9_]+' '
    { $0 = " " $0; out = ""
      while (match($0, re)) {
        m = substr($0, RSTART + 1, RLENGTH - 1)
        if (!(m in id)) { n++; split(m, p, "."); id[m] = p[1] ".e" n }
        out = out substr($0, 1, RSTART) id[m]
        $0 = substr($0, RSTART + RLENGTH)
      }
      print substr(out $0, 2) }' > "$F"; then
  rm -f "$F"; echo "ERROR: the log could not be saved" >&2; exit 1
fi
echo "Log of the last 24 hours in $F ($(wc -l < "$F") lines)"
echo "Read it before you share it: names of people, rooms and devices can still be in it."
)
```

**Add-on:** Settings › Add-ons › xomtra › **Log** shows the last part of the log; copy
the lines around the problem. Before you share them, replace tokens, IP addresses, host
names, names of people, rooms and devices with placeholders, and leave out the lines of
`xomtra.audit` (the audit, which names users).

### 3. Where to send it

- Attach the diagnostics to the [bug report](https://github.com/xomtra/xomtra/issues/new/choose).
- Send the log rather by e-mail to **support@xomtra.com** than in the public issue, and
  write the issue number into the subject. We use it only to solve your problem.
- Never send tokens, your `.env`, the files of `secrets` or of the databases.
- Delete the saved diagnostics and log files once the problem is solved.

xomtra sends nothing of this by itself: diagnostics and logs leave your machine only when
you send them.
