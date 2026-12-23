# xomtra

Long-term memory and analytics for your Home Assistant AI. xomtra keeps years of
[Home Assistant](https://www.home-assistant.io/) history in its own Data Lake, finds
correlations and anomalies every night and lets AI assistants (e.g. Claude) ask about it
through the [Model Context Protocol](https://modelcontextprotocol.io/). It works
alongside ha-mcp and the built-in MCP server of Home Assistant and is read only by
design: it never calls Home Assistant services. Website: [xomtra.com](https://xomtra.com).

> **Status:** pre-beta (phase 1c). The Home Assistant add-on (amd64, aarch64) and Docker
> Compose (amd64) can be installed from the releases; a public beta follows. Expect
> changes to settings and tools between minor versions; every release lists them in
> [CHANGELOG.md](CHANGELOG.md) with upgrade notes.

Tested AI assistants: Claude Desktop and Claude Code in your network (every
installation), Claude.ai and Grok when the Docker installation is reachable from the
internet with the Home Assistant sign-in. ChatGPT and other MCP clients (OAuth, or
Streamable HTTP with a token header) should work but are not tested yet. See [choosing an installation](docs/setup/choose-edition.md),
[known limitations](docs/known-limitations.md) and how to run it
[together with ha-mcp](docs/setup/with-ha-mcp.md).

Sign-in: Home Assistant account (default) or Microsoft Entra ID; roles
(`xomtra.Admin`, `xomtra.Reader`) are kept in xomtra's own database.

## Repository layout

| Path | Contents |
| --- | --- |
| `packages/hacore` | Core library: Home Assistant WebSocket client, registries, history/statistics, DuckLake lake, analyses (catalog, correlations, anomalies, findings), migrations |
| `services/mcp-server` | MCP server (FastMCP) with personal tokens or OAuth sign-in, and the admin pages |
| `services/ingest` | Ingest: live stream, scheduled jobs (the worker in the add-on, Dagster in Docker Compose), SQLMesh models (bronze → silver) |
| `addon/xomtra` | Home Assistant add-on: one container with Postgres, worker, MCP server and admin (Ingress) |
| `deploy/compose` | Docker Compose stack: Caddy, MCP server, admin, ingest, Dagster, Postgres (DuckLake catalog, state), SeaweedFS (S3) |
| `deploy/caddy` | Caddy image (local CA, or Let's Encrypt via ACME DNS-01 for access from the internet) and the access rules |
| `deploy/vm` | Bootstrap script for a Debian 13 host VM |
| `docs/setup` | Installation and setup guides |
| `docs/security.md` | Security principles as the code implements them |
| `docs/analysis-evaluation.md` | How the analyses are evaluated, with the measured results |

## Quick start (local development)

Requirements: [uv](https://docs.astral.sh/uv/), Docker with Compose v2.

```bash
uv sync                      # create .venv with all workspace packages + dev tools
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest

# Contract tests against a real Home Assistant in a container (see the CI `contract` job)
docker run -d --name ha -p 127.0.0.1:8123:8123 \
  -v "$PWD/packages/hacore/tests/contract/ha-config:/config" homeassistant/home-assistant:stable
XOMTRA_CONTRACT_HA_URL=http://127.0.0.1:8123 uv run pytest -m contract

# No .env needed (ADR 077); then `docker compose exec admin xomtra-admin setup-link`.
docker compose -f deploy/compose/compose.yaml -f deploy/compose/compose.dev.yaml up -d --build
```

For local development the MCP server can run with `XOMTRA_AUTH_MODE=none`, which is
only allowed when it listens on a loopback address (local development).

## Releases and installation

**Home Assistant add-on:** add this repository to your Home Assistant with one click:

[![Open your Home Assistant instance and show the add add-on repository dialog with this repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fxomtra%2Fxomtra)

Or add `https://github.com/xomtra/xomtra` under Settings → Add-ons → Add-on store → ⋮ →
Repositories.

**Docker Compose** on any Linux machine: `docker compose up -d` in `deploy/compose`, then
connect Home Assistant in the browser, see [docs/setup/docker.md](docs/setup/docker.md).

Releases follow Semantic Versioning; each one lists its images pinned by digest and the
changes in [CHANGELOG.md](CHANGELOG.md). Install and upgrade from a release tag as
described in [docs/releasing.md](docs/releasing.md), then follow the
[setup guides](docs/setup/README.md).

## News and privacy

Once a day the admin GUI downloads signed news (security notices, new versions) from
`news.xomtra.com`. The request carries only the version and the edition. Only when an
administrator turned it on does it also carry an anonymous count mark, once a day. It
carries no ID and nothing from Home Assistant. The server sees the IP address, as with
any request, and does not store it. The news are on by default
and can be turned off (`XOMTRA_NEWS=false` or the add-on option `news`); the count mark
is off until an administrator turns it on in the admin GUI, and `XOMTRA_NEWS_COUNT=false`
(`news_count`) forbids it; see [docs/setup/news.md](docs/setup/news.md).
Apart from this and the connections you set up yourself (Home Assistant, the sign-in
provider, certificates for access from the internet), xomtra sends nothing anywhere,
except the optional Open-Meteo weather archive (off by default).

## Security

Please report vulnerabilities privately, see [SECURITY.md](SECURITY.md).
Container images are published to `ghcr.io/xomtra/` and signed with
[cosign](https://docs.sigstore.dev/) v3 (keyless, GitHub OIDC; the signature is stored
in the new bundle format, which cosign v2 does not find). Verify with cosign v3 before
deploying (the identity is case-sensitive and uses the lowercase `xomtra/xomtra`). Released
images carry a second signature from the release workflow, see
[docs/releasing.md](docs/releasing.md); development builds of `main` only this one:

```bash
cosign verify ghcr.io/xomtra/xomtra-mcp@sha256:<digest> \
  --certificate-identity-regexp '^https://github.com/xomtra/xomtra/\.github/workflows/ci\.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## License

[Apache License 2.0](LICENSE).
