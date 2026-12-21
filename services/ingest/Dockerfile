# syntax=docker/dockerfile:1
# Build context: repository root (uv workspace).
#   docker build -f services/ingest/Dockerfile -t xomtra-ingest .
# One image, several roles (compose `command`): `xomtra-ingest stream`,
# `dagster-daemon run`, `dagster-webserver`, and one-off CLI tasks.

ARG PYTHON_IMAGE=python:3.13-slim-trixie@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90

ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    XOMTRA_DUCKDB_EXTENSION_DIR=/app/duckdb_extensions
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY packages ./packages
COPY services ./services
RUN uv sync --locked --no-dev --no-editable --package xomtra-ingest
# DuckDB extensions are downloaded at build time (no internet access at runtime).
RUN /app/.venv/bin/python -m hacore.lake install-extensions
# Compose edition (ADR 077): every Python process (also the Dagster CLI, whose instance
# config reads the Postgres password from the environment before any xomtra code is
# imported) loads its secrets file first, when XOMTRA_SECRETS_FILE is set.
RUN echo "import os; os.environ.get('XOMTRA_SECRETS_FILE') and __import__('hacore.secretstore').secretstore.load_env()" \
      > "$(/app/.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')/xomtra_secrets.pth"
COPY services/ingest/dagster /app/dagster

FROM ${PYTHON_IMAGE} AS runtime
LABEL org.opencontainers.image.source="https://github.com/xomtra/xomtra" \
      org.opencontainers.image.description="xomtra ingest (stream, Dagster, SQLMesh)" \
      org.opencontainers.image.licenses="Apache-2.0"
# Security floors for Debian packages ahead of the next base image digest (Trivy image
# scan). The CI build cache reuses the `apt-get upgrade` layer, so a fix released after it
# was cached only lands when this line changes; the check fails the build if the mirror
# does not ship the floor yet or the package is missing (fail closed). Drop an entry
# once the base image ships it (scripts/tests/test_deb_floors.py runs the check).
ARG DEB_FLOORS="libssl3t64:3.5.10-1~deb13u1 openssl:3.5.10-1~deb13u1 openssl-provider-legacy:3.5.10-1~deb13u1 libc6:2.41-12+deb13u6 libc-bin:2.41-12+deb13u6 login.defs:1:4.17.5-0+deb13u1 passwd:1:4.17.5-0+deb13u1"
RUN apt-get update \
 && apt-get -y upgrade \
 && { [ -n "${DEB_FLOORS}" ] || { echo "DEB_FLOORS is empty" >&2; exit 1; }; } \
 && for floor in ${DEB_FLOORS}; do \
      pkg="${floor%%:*}"; want="${floor#*:}"; \
      have="$(dpkg-query -W -f='${Version}' "$pkg" 2>/dev/null || true)"; \
      [ -n "$have" ] && dpkg --compare-versions "$have" ge "$want" \
        || { echo "security floor not met: $pkg '$have' < $want" >&2; exit 1; }; \
    done \
 && rm -rf /var/lib/apt/lists/* \
 && python -m pip uninstall -y pip \
 && rm -rf /usr/local/lib/python3.13/ensurepip /usr/local/bin/pip* \
 && groupadd --system --gid 10001 xomtra \
 && useradd --system --uid 10001 --gid xomtra --home-dir /data --no-create-home xomtra \
 && mkdir -p /data /lake && chown xomtra:xomtra /data /lake
COPY --from=build /app /app
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    XOMTRA_DUCKDB_EXTENSION_DIR=/app/duckdb_extensions \
    DAGSTER_HOME=/app/dagster \
    HOME=/data
USER 10001:10001
WORKDIR /data
VOLUME ["/data"]
# No HEALTHCHECK here: it differs per role (stream heartbeat, Dagster UI) and lives in
# compose.yaml; "HEALTHCHECK NONE" would make "docker compose up --wait" fail.
ENTRYPOINT []
CMD ["xomtra-ingest", "--help"]
