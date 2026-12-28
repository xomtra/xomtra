# Releases

xomtra is released as one product: every package, service and container image of a
release carries the same version (ADR 045).

## Versions and channels

- [Semantic Versioning](https://semver.org/): tags `vX.Y.Z`, pre-releases `vX.Y.Z-rc.N`
  (also `-alpha.N`, `-beta.N`). Python packages use the PEP 440 spelling of the same
  version (`0.2.0-rc.1` → `0.2.0rc1`).
- Before 1.0.0 a **minor** release may break things (configuration, schema, API); the
  CHANGELOG lists each such change with an upgrade note. A **patch** release is always a
  drop-in update.
- Image tags in `ghcr.io/xomtra/xomtra-{mcp,ingest,caddy}` and of the Home
  Assistant add-on `xomtra-addon-{amd64,aarch64}` (the Supervisor pulls the tag of the
  `version` in `addon/xomtra/config.yaml`, which `prepare` sets):

  | Tag | Moves? | Meaning |
  | --- | --- | --- |
  | `X.Y.Z`, `X.Y.Z-rc.N` | never | exactly one release |
  | `X.Y` (and `X` from 1.0) | yes | latest patch of that line |
  | `latest` | yes | stable channel: latest stable release that passed the 24 h canary (`promote.yml`) |
  | `beta` | yes | beta channel: latest release or pre-release |
  | `main`, `sha-<commit>` | `main` yes | development builds of every commit of `main` |

  Deploy by digest (see below); moving tags are for discovery only.

## How a release works

Nothing is rebuilt for a release. Every commit of `main` already gets images that passed
`lint`, `test`, `contract`, `trivy` and `build`, tagged `sha-<commit>` and signed by
`ci.yml`. Pushing a signed tag starts [`release.yml`](../.github/workflows/release.yml),
which

1. checks that the tag is annotated, signed (verified by GitHub) and points to a commit
   of `main`, and that the versions, compose defaults and CHANGELOG of that commit match
   the tag (`scripts/release.py check`);
2. waits for the main CI images of that commit and verifies they were signed by `ci.yml`
   on `main` for exactly that commit;
3. adds the release tags to those images (same digests) and signs them again with the
   identity `release.yml@refs/tags/vX.Y.Z`; an existing `X.Y.Z` is never moved; `latest`
   is not among them (see *Canary and the stable channel*);
4. publishes a GitHub release with the CHANGELOG section, the digests and the asset
   `xomtra-X.Y.Z-images.env` (pinned image references), `xomtra-X.Y.Z-compose.tar.gz`
   (the directory `xomtra/deploy/compose` of the tag, for an installation without git)
   and the Claude Desktop extension, plus `SHA256SUMS`.

## Staging (ADR 103)

Every published release (pre-releases included) starts
[`staging.yml`](../.github/workflows/staging.yml) when the workflow *Release* of its tag
has succeeded (a release published by hand starts it too): it installs the release from its
assets as a user would (archive, `images.env`, `SHA256SUMS`, release signature of each
image) next to a fake Home Assistant that replays a synthetic household
(`testing/xomtra_testing/replay_ha.py`, 60 days of history, live events), runs the daily
jobs (sync, backfill, transform, catalog, correlations, anomalies) and then 90 minutes of
the live stream. It fails when a job fails, a service restarts or is unhealthy, the
stream falls more than 15 minutes behind, the household yields no finding or a service
logs a traceback. The job summary and the artifact `staging-<tag>` hold the metrics of
the weekly dogfooding report (start-up time, ingest lag, lake size, memory peak per
service, findings, errors, job durations). Synthetic data only. Re-run it for any tag
with *Run workflow* (`tag`, `soak_minutes`).

## Cutting a release (maintainer)

```bash
git switch -c release-0.2.0 origin/main
uv run python scripts/release.py prepare 0.2.0   # versions, compose defaults, CHANGELOG, uv.lock
# stops unless HEAD is the tip of main with a green CI (below); prints the run for the PR
# merges changelog.d/ into CHANGELOG.md; review it (upgrade notes!), commit,
# open PR "Release 0.2.0" from the branch release-0.2.0 with the PR template's sections
# (pr-rules needs "Review rounds: <n>" and "Risk evidence: ..." there too), squash-merge
git switch main && git pull
# wait until the CI run of the merge commit on main is green (publish jobs included)
git tag -s v0.2.0 -m "xomtra 0.2.0"
git push origin v0.2.0
```

### Green CI of `main` (ADR 134)

`prepare` asks the GitHub API and changes no file unless all of this holds:

- the checked out commit is the tip of `main` on GitHub;
- the run of `ci.yml` for the push of that commit has finished with success and each of
  its jobs is green, the publish jobs included (a skipped job is not green);
- every required check of the ruleset of `main`, read at that moment, is a green job of
  that run. The checks that run only on pull requests (`PR_ONLY_CHECKS` in
  `scripts/release.py`) passed before the merge; a new one has to be added there.
  `prepare` does not read their results: a commit that the maintainer merged past the
  ruleset is not noticed here;
- once the check `evaluation` is a required one, its own run for the push of that commit
  (`OWN_WORKFLOW_CHECKS`) has finished and is green in the same way.

When the API cannot be read, redirects or lists fewer runs or jobs than it counts,
`prepare` stops too; there is no switch to skip the check.
If GitHub never started the run or cancelled it, re-run it, or release from the next
commit of `main`. No token is needed; `GITHUB_TOKEN` or `GH_TOKEN` raises the rate limit.
Name the printed run in the release pull request.

`prepare` runs once, before the first commit of the release branch. To repeat it, start the
branch again from `origin/main`; a correction of the CHANGELOG is an ordinary commit. After
a change of this check run `uv run python scripts/tests/mutate_release_green_main.py` by
hand (about 6 minutes): the negative tests must catch every deliberate error in it.

### Contents of the images (ADR 144)

No image contains the packages `commvault` and `rdbms`, not even turned off: they belong
to another product (ADR 156). The word `rdbms` alone may stand in files of libraries and in
the files of the distribution under `[rdbms]` of the list. Until Gate β the data
sources and MCP tools are exactly those of
[`release_contents.toml`](../scripts/ci/release_contents.toml).
`scripts/ci/release_contents.py` examines the finished images: in `build` and
`upgrade (add-on)` before the merge, and in `publish` the pushed digest of each
architecture before it is signed and tagged; `release.yml` refuses an image without that signature.
It fails on an item that is not on the list and on one that is only on the list. A data
source shows as a package, file, dependency or library of ours, a client of a network or
database, or a table; a file outside the packages is listed unless Python or the
distribution brought it. An MCP tool counts when its code is there, registered or not.
The tag `main` moves only after the check and the signature. When the check stops a
wanted change, for example a new module, add the line it prints; the maintainer approves
the list as its code owner.

A compiled file of ours must be what the Python of the image compiles its source to. The
list shows that something was added, not what a listed file does. A change inside a
listed file is left to the review of the pull request unless it adds an item of a kind
the list has. So are the content of a listed loose file, a library in `uv.lock` that
only a library of others needs, the packages of the distribution, code inside the
packages of others or of Python, compressed files, settings and records where the system
keeps its own, and files that a later layer of the image deletes. `aarch64` is examined
only after the merge, before the signature. Each such change is a change of a
Dockerfile, of `uv.lock` or of a listed file, in a pull request the maintainer approves.

### Risk evidence in the release pull request (ADR 144)

The maintainer accepted the remaining risk of prompt injection until the behavioural test
of Gate β. A release with code of the migration phases M3, M4, M5 or M7 renews the
evidence in the line `Risk evidence:` of its pull request: the commit, the CI run with the
boundary tests and the negative tests another session wrote for the changed part. Any
other release says `no code of phases M3, M4, M5 or M7 since vX.Y.Z`. `pr-rules` fails a
release pull request without it.

### Canary and the stable channel (ADR 103)

A stable release first reaches the `beta` channel only: its images get `X.Y.Z`, `X.Y`
and `beta`, and its GitHub release is published but not marked as latest. The
maintainer's own installation runs it as the canary for 24 hours, while `staging.yml`
checks it next to the replay Home Assistant (see *Staging*). After that the maintainer
runs [`promote.yml`](../.github/workflows/promote.yml) with the tag (*Run workflow*). It
refuses a pre-release, a release published less than 24 hours ago, a tag without a green
staging run and a tag older than the current latest release. The maintainer may promote
before 24 hours by writing the reason into *canary_override* (at least 10 characters); the
reason and the hours are written to the job summary and the log, and the other checks
stay (ADR 130). Otherwise it moves `latest` of every image to the digest of `X.Y.Z`
(nothing rebuilt or re-signed) and marks the GitHub release as latest. If the canary
shows a problem, do not promote: fix forward with a patch release. The add-on has one
channel: the Supervisor offers the version of `addon/xomtra/config.yaml` on `main` as
soon as its images exist, so the canary does not hold back add-on users.

Pre-release: `prepare 0.2.0-rc.1` bumps the versions but leaves the CHANGELOG and the
fragments alone; its release notes are the `[Unreleased]` section with the fragments. The
final `prepare 0.2.0` merges the fragments, moves that section under the version and
removes the fragments; `check` fails when a fragment is left.

If the release workflow fails before the images were tagged (for example the main CI was
not finished), re-run it. The upgrade tests take as the previous release the highest
stable tag whose GitHub release is published and that is not the commit they test
(`scripts/ci/previous-release.sh`), so a tag pushed too early does not fail them. After a
release is published it is immutable: fix forward with a patch release, never move or
delete a tag.

Every pull request with a user-visible change adds a fragment
`changelog.d/<PR>.<kind>.md` ([changelog.d](../changelog.d/README.md)); only the release
pull request edits [CHANGELOG.md](../CHANGELOG.md) (ADR 105).

### Schema changes and the upgrade test (ADR 101)

- The schema of the databases and of the lake changes only through a new migration
  (`packages/hacore/src/hacore/migrations/<component>/NNNN_name.sql`, lake: a new
  `Step` in `migrations/lake.py`), never by editing an applied one. Destructive changes
  (DROP, a changed type) take two steps over two minor releases: stop using it, then
  drop it.
- `prepare` refuses a release whose schema versions differ from the previous tag
  without an upgrade note that says so and recommends a backup before the upgrade, in
  one entry: a fragment `changelog.d/<PR>.upgrade.md` (or `Upgrade note: ... back up ...`
  under `[Unreleased]`; text elsewhere that only mentions both words does not count)
  (`python3 scripts/release.py schema` shows the versions; the tags must be fetched).
  There is no downgrade: going back means restoring that backup.
- The CI jobs `upgrade (compose)` and `upgrade (add-on)` start the previous stable
  release (its release archive and images pinned by digest, the add-on image of the
  same version) with the data of a throwaway Home Assistant, then upgrade to the
  commit and check the migrations, the rows of the lake, the `finding_id`s, the tokens
  and the audit. They run on every pull request and are required checks of the
  ruleset of `main` (from the app GitHub Actions), so no pull request merges with a
  red upgrade test, whether or not it changes a schema; the publish jobs of `main`
  need them too. Both scripts retry the pull of the N-1 images, so a dropped
  connection to the registry does not fail them. Locally: `scripts/ci/upgrade-compose.sh` and
  `scripts/ci/upgrade-addon.sh` (see their headers).

### The restore test

The CI jobs `restore (compose)` and `restore (add-on)` restore a backup of this commit's
version on every pull request (ADR 103):

- `scripts/ci/restore-compose.sh` runs the blocks of [backup.md](setup/backup.md) as they
  are written there: a hot backup while the lake is written to, a cold backup, and each
  restored into an empty machine. It then compares the content of every table with the
  original, reads every file the restored catalog names, and checks a token, the audit,
  the settings, the stored Home Assistant connection and the local CA.
- `scripts/ci/restore-addon.sh` packs `/data` of the add-on without `backup_exclude` of
  its `config.yaml`, as the Supervisor does, and starts the add-on on the unpacked copy:
  tokens and settings are kept, the lake starts anew. Loading the history from Home
  Assistant again is not part of it.

They do not restore a backup of an older version: a backup is restored on its own version
and then upgraded, which the upgrade tests cover.

## Installing a release

```bash
curl -fLO https://github.com/xomtra/xomtra/releases/download/v0.2.0/xomtra-0.2.0-compose.tar.gz
curl -fLO https://github.com/xomtra/xomtra/releases/download/v0.2.0/SHA256SUMS
sha256sum --ignore-missing -c SHA256SUMS
tar -xzf xomtra-0.2.0-compose.tar.gz
cd xomtra/deploy/compose
cp .env.example .env && chmod 600 .env
# fill in .env, then add the three *_IMAGE lines of xomtra-0.2.0-images.env
# (release assets) so that the images are pinned by digest; replace them at every upgrade
```

Optional: verify the release signature of each image (cosign v3) before the first start:

```bash
cosign verify ghcr.io/xomtra/xomtra-mcp@sha256:<digest> \
  --certificate-identity https://github.com/xomtra/xomtra/.github/workflows/release.yml@refs/tags/v0.2.0 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Without cosign installed, run the same command in its official container, pinned by
digest (the image is ignored by `docker compose down --rmi all`; remove it with
`docker image rm` when you no longer need it):

```bash
COSIGN=ghcr.io/sigstore/cosign/cosign:v3.1.6@sha256:7d08ec40d6f6fd9ced81a498c367ee6d4dd90d73218f58a791f78661bdbef769
docker run --rm "$COSIGN" verify ghcr.io/xomtra/xomtra-mcp@sha256:<digest> \
  --certificate-identity https://github.com/xomtra/xomtra/.github/workflows/release.yml@refs/tags/v0.2.0 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## Upgrading an installation

1. Read the CHANGELOG entries between your version and the target (upgrade notes, new
   `.env` variables).
2. Back up `.env` and the compose directory, and the data
   ([backups](setup/backup.md)).
3. Replace the compose directory with the one of the new tag, keep your `.env`, put in
   the `*_IMAGE` lines of the new release and add any new variables.
4. Optionally verify the signatures, then `docker compose pull && docker compose up -d`.
5. Roll back by restoring the backup and the previous `*_IMAGE` lines (pinned by
   digest, so the old images are pulled again).

**From 0.4.x (code name HAmmond) to xomtra** (ADR 071): after step 3, with the new
`*_IMAGE` lines in `.env` but before starting anything, run
`sh migrate-from-hammond.sh` in the compose directory instead of step 4. It stops the old
stack, rewrites `.env` (`XOMTRA_*`, roles, bucket, compose project `xomtra`), copies
the volumes, renames the Postgres roles, copies the lake bucket, points the DuckLake
catalog to it and starts the new stack. The old volumes, the old bucket and
`.env.bak-hammond` stay as the rollback until you remove them. Afterwards: give the roles
on the admin page **Users** (Entra app roles give none, ADR 126; the first admin with
`xomtra-admin setup-link`), rename the Home Assistant
labels to `xomtra_no_ingest`/`xomtra_no_analysis` and issue new personal tokens.

## Repository settings (one-time, maintainer)

- Ruleset for tags `v*`: restrict updates and deletions; restrict creations with bypass
  only for repository admins.
- Settings → General → Releases: enable release immutability.
- Settings → Environments → `release` (created by the first run): deployment tags `v*`
  only; optionally a required reviewer.
