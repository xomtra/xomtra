"""Status data for the admin pages (trusted, fixed SQL on the read-only lake)."""

from __future__ import annotations

import asyncio
import errno
import logging
import socket
import ssl
from collections.abc import Callable
from typing import Any

import duckdb
from websockets.exceptions import InvalidMessage, InvalidStatus, InvalidURI

from hacore import HAAuthError, HAError, HAProtocolError, fetch_registries
from hacore.data_account import (
    DataAccountAdminError,
    DataAccountError,
    DataAccountUnknownError,
    data_connection,
    through_supervisor,
)
from hacore.ha_instance import Identity, fetch_identity
from xomtra_mcp.data import DataAccess, jsonable

type Row = dict[str, Any]

logger = logging.getLogger(__name__)


def failure(err: BaseException) -> Row:
    """The status of a connection that failed with ``err``."""
    return {
        "configured": True,
        "ok": False,
        "error": explain(err),
        "error_type": type(err).__name__,
        "detail": f"{type(err).__name__}: {err}"[:300],
        # ADR 126 D: True for an administrator's token, None if HA did not say.
        **(
            {"data_admin": True if isinstance(err, DataAccountAdminError) else None}
            if isinstance(err, DataAccountError)
            else {}
        ),
    }


async def ha_status(url: str | None, token: str | None) -> Row:
    if not (url and token):
        return {"configured": False}
    try:
        async with asyncio.timeout(15), data_connection(url, token) as ha:
            snapshot = await fetch_registries(ha)
            version = ha.ha_version
    except (HAError, TimeoutError, OSError) as err:
        return failure(err)
    return {
        "configured": True,
        "ok": True,
        "version": version,
        "areas": len(snapshot.areas),
        "devices": len(snapshot.devices),
        "entities": sum(snapshot.domain_counts().values()),
        # Checked by data_connection; absent for the Supervisor.
        **({} if through_supervisor(url) else {"data_admin": False}),
    }


def _causes(err: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: BaseException | None = err
    while current is not None and current not in chain:
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


# OpenSSL reasons when an https:// address reaches a plain HTTP server.
_PLAIN_HTTP = {"WRONG_VERSION_NUMBER", "RECORD_LAYER_FAILURE", "PACKET_LENGTH_TOO_LONG"}


def _timed_out(c: BaseException) -> bool:
    return isinstance(c, TimeoutError) or (
        isinstance(c, OSError) and c.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH)
    )


# The first cause in the chain that matches decides the sentence (translated in the GUI).
EXPLANATIONS: list[tuple[Callable[[BaseException], bool], str]] = [
    (
        lambda c: isinstance(c, DataAccountAdminError),
        "This token belongs to an administrator of Home Assistant. xomtra does not use it: "
        "it would control the whole house if it leaked.",
    ),
    (
        lambda c: isinstance(c, DataAccountUnknownError),
        "Home Assistant did not say whether xomtra's account is an administrator, so xomtra "
        "does not use the connection. Try again.",
    ),
    (
        lambda c: isinstance(c, HAAuthError),
        "Home Assistant rejected the access token. Create a new long-lived access token "
        "and paste it whole.",
    ),
    (
        lambda c: isinstance(c, ssl.SSLCertVerificationError),
        "This server does not trust the certificate of Home Assistant (self-signed, or "
        "issued for another name). Use the http:// address in your network, or the name "
        "the certificate was issued for.",
    ),
    (
        lambda c: isinstance(c, ssl.SSLError) and c.reason in _PLAIN_HTTP,
        "Home Assistant does not use HTTPS at this address. Try the same address with "
        "http:// instead of https://.",
    ),
    (
        lambda c: isinstance(c, socket.gaierror),
        "This server cannot resolve the name in the address. Use the IP address of Home "
        "Assistant instead, for example http://192.168.1.10:8123.",
    ),
    (
        lambda c: isinstance(c, ConnectionRefusedError),
        "Nothing answers on this address and port. Home Assistant normally uses the port 8123.",
    ),
    (
        lambda c: isinstance(c, InvalidURI),
        "The address is not valid. Enter it like http://192.168.1.10:8123.",
    ),
    (
        lambda c: isinstance(
            c, (InvalidStatus, InvalidMessage, HAProtocolError, ConnectionResetError)
        ),
        "Something other than Home Assistant answered at this address. Check the address "
        "and the port; if Home Assistant uses HTTPS, use https://, and a reverse proxy "
        "must pass WebSockets.",
    ),
    (
        _timed_out,
        "Home Assistant did not answer in time. Check that this server can reach it: the "
        "address, the port and a firewall between them.",
    ),
]


FALLBACK = "Home Assistant cannot be reached at this address."


def explain(err: BaseException) -> str:
    """A sentence for the admin GUI on why Home Assistant cannot be reached (translated).

    The technical message stays next to it as a detail.
    """
    for cause in _causes(err):
        for matches, sentence in EXPLANATIONS:
            if matches(cause):
                return sentence
    return FALLBACK


def _rows(cur: duckdb.DuckDBPyConnection, sql: str, params: Any = None) -> list[Row]:
    try:
        cur.execute(sql, params)
    except duckdb.CatalogException:
        return []  # not created yet (fresh installation)
    cols = [d[0] for d in cur.description or []]
    return [{c: jsonable(v) for c, v in zip(cols, r, strict=True)} for r in cur.fetchall()]


# The DuckLake catalog attached next to the lake (Postgres or a local DuckDB file).
_META = "__ducklake_metadata_lake"


def _storage(cur: duckdb.DuckDBPyConnection) -> tuple[int | None, int | None]:
    """Files awaiting deletion and the bytes of every file in the catalog.

    ``ducklake_table_info`` counts only the current data. The catalog also lists files
    that only older snapshots (time travel) or dropped tables still use, and the files
    no snapshot uses any more: the daily maintenance deletes those, until then they take
    space in the object storage, and their size is no longer in the catalog.
    ``(None, None)`` when the catalog cannot be read.
    """
    try:
        rows = _rows(
            cur,
            "SELECT (SELECT count(*) "
            f"FROM {_META}.ducklake_files_scheduled_for_deletion) AS awaiting, "
            f"(SELECT coalesce(sum(file_size_bytes), 0) FROM {_META}.ducklake_data_file) + "
            f"(SELECT coalesce(sum(file_size_bytes), 0) FROM {_META}.ducklake_delete_file) "
            "AS catalog_bytes",
        )
    except duckdb.Error:
        logger.warning("Admin: the DuckLake catalog tables are not readable", exc_info=True)
        return None, None
    if not rows:
        return None, None
    return rows[0]["awaiting"], rows[0]["catalog_bytes"]


def lake_overview(data: DataAccess) -> Row:
    with data.trusted_cursor() as cur:
        fresh = _rows(
            cur,
            "SELECT max(last_updated) AS last_state FROM lake.bronze.ha_states "
            "WHERE last_updated >= now() - INTERVAL 2 DAY",
        )
        stats = _rows(
            cur,
            "SELECT max(period_start) AS last_statistic FROM lake.bronze.ha_statistics "
            "WHERE period = 'hour' AND period_start >= now() - INTERVAL 3 DAY",
        )
        size = _rows(
            cur,
            "SELECT sum(file_size_bytes + delete_file_size_bytes) AS lake_bytes "
            "FROM ducklake_table_info('lake')",
        )
        awaiting, catalog_bytes = _storage(cur)
    lake_bytes = size[0]["lake_bytes"] if size else None
    old_bytes = None
    if catalog_bytes is not None:
        old_bytes = max(int(catalog_bytes) - int(lake_bytes or 0), 0)
    return {
        "last_state": (fresh[0]["last_state"] if fresh else None),
        "last_statistic": (stats[0]["last_statistic"] if stats else None),
        "lake_bytes": lake_bytes,
        "old_snapshot_bytes": old_bytes,
        "files_awaiting_deletion": awaiting,
    }


def catalog_kinds(data: DataAccess) -> list[Row]:
    """Entities per kind from the daily profile (top of the catalog)."""
    with data.trusted_cursor() as cur:
        return _rows(
            cur,
            "SELECT kind, count(*) AS entities, count(*) FILTER (WHERE stale) AS stale, "
            "max(profiled_at) AS profiled_at FROM lake.catalog.entity GROUP BY ALL ORDER BY 2 DESC",
        )


def drift_counts(data: DataAccess, days: int = 7) -> list[Row]:
    """Entity changes per type in the last ``days`` (top of Entity changes)."""
    with data.trusted_cursor() as cur:
        return _rows(
            cur,
            "SELECT drift_type, count(*) AS n FROM lake.catalog.drift "
            "WHERE detected_at >= now() - to_days(?) GROUP BY ALL ORDER BY 2 DESC",
            [days],
        )


def table_sizes(data: DataAccess) -> list[Row]:
    with data.trusted_cursor() as cur:
        return _rows(
            cur,
            "SELECT t.schema_name AS schema, t.table_name AS table, "
            "t.estimated_size AS rows, i.file_count AS files, "
            "round(i.file_size_bytes / 1048576, 1) AS size_mib, "
            "i.delete_file_count AS delete_files "
            "FROM duckdb_tables() AS t "
            "JOIN ducklake_table_info('lake') AS i ON i.table_name = t.table_name "
            "WHERE t.database_name = 'lake' ORDER BY i.file_size_bytes DESC",
        )


def catalog_rows(
    data: DataAccess, query: str = "", kind: str = "", only_stale: bool = False, limit: int = 500
) -> list[Row]:
    where, params = ["TRUE"], []
    for token in query.lower().split()[:10]:
        where.append(
            "contains(lower(concat_ws(' ', entity_id, name, area_name, device_name, "
            "device_class, unit_of_measurement)), ?)"
        )
        params.append(token)
    if kind:
        where.append("kind = ?")
        params.append(kind)
    if only_stale:
        where.append("stale")
    with data.trusted_cursor() as cur:
        return _rows(
            cur,
            "SELECT entity_id, name, area_name, kind, unit_of_measurement, changes_per_day, "
            "numeric_share, missing_share, value_min, value_p50, value_max, last_seen, "
            f"stale, range_shift FROM lake.catalog.entity WHERE {' AND '.join(where)} "
            f"ORDER BY entity_id LIMIT {int(limit)}",
            params,
        )


def catalog_profiled(data: DataAccess) -> bool:
    """True once the daily profile has written ``catalog.entity`` (False on a new lake)."""
    with data.trusted_cursor() as cur:
        return bool(_rows(cur, "SELECT 1 AS x FROM lake.catalog.entity LIMIT 1"))


def drift_rows(data: DataAccess, days: int = 30, limit: int = 1000) -> list[Row]:
    with data.trusted_cursor() as cur:
        return _rows(
            cur,
            "SELECT detected_at, entity_id, drift_type, field, old_value, new_value "
            "FROM lake.catalog.drift WHERE detected_at >= now() - to_days(?) "
            f"ORDER BY detected_at DESC, entity_id LIMIT {int(limit)}",
            [int(days)],
        )


async def ha_identity(url: str, token: str) -> Identity | None:
    """Fingerprint of the instance at ``url`` (ADR 096); None if it cannot be read.
    Raises :class:`DataAccountError` when the account of the token is refused."""
    try:
        async with asyncio.timeout(20), data_connection(url, token) as ha:
            return await fetch_identity(ha)
    except DataAccountError:
        raise
    except (HAError, TimeoutError, OSError) as err:
        logger.warning("Home Assistant instance at %s not identified: %s", url, err)
        return None
