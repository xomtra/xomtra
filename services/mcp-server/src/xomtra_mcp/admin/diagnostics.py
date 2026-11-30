"""Diagnostic bundle for support (ADR 114).

One readable JSON file that an administrator downloads from the overview (or prints
with ``xomtra-admin diagnostics``) and attaches to a report when they choose to. Nothing
is sent anywhere.

The content is an allowlist (:data:`FIELDS`): :func:`check` refuses any key that is not
listed, so a new field needs a change here and in the tests. Never in the bundle:
tokens, passwords, keys, the address of Home Assistant (only its class), users, the
audit, entities, areas, devices, state values, findings or the ID of the HA instance.
Logs are not in it either: the admin GUI cannot read the logs of the other services
without the Docker socket or a Supervisor token (ADR 107); they are collected by the
user with redaction (docs/setup/troubleshooting.md).
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import logging
import os
import platform
import re
import shutil
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import duckdb

from hacore.analysis_settings import RETENTION_SPECS, SPECS
from hacore.edition import edition_from_env
from hacore.migrations import lake as lake_schema
from xomtra_mcp import __version__
from xomtra_mcp.admin import status

if TYPE_CHECKING:
    from xomtra_mcp.admin.app import AdminApp

logger = logging.getLogger(__name__)

FORMAT = 1
# Longest text value: versions, time zones, timestamps and the fixed sentences of
# status.explain fit; a value that does not is not what the allowlist intends.
MAX_TEXT = 200
FILENAME = "xomtra-diagnostics-{version}-{date}.json"
# Names that only a home network resolves; any other name is "name".
_LOCAL_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain")

#: The allowlist: section -> its keys. Maps of settings are checked against SPECS.
FIELDS: dict[str, frozenset[str]] = {
    "": frozenset(
        {"format", "created_at", "version", "environment", "config", "home_assistant", "lake"}
        | {"tokens"}
    ),
    "version": frozenset({"xomtra", "edition", "install", "arch", "python", "duckdb"}),
    "environment": frozenset(
        {
            "memory_total_mib",
            "memory_limit_mib",
            "cpus",
            "disk_free_gib",
            "disk_total_gib",
            "access_mode",
            "auth_mode",
            "time_zone",
            "time_zone_source",
        }
    ),
    "config": frozenset({"analysis", "retention"}),
    "home_assistant": frozenset(
        {
            "configured",
            "address",
            "reachable",
            "error",
            "error_type",
            "version",
            "areas",
            "devices",
            "entities",
        }
    ),
    "lake": frozenset(
        {
            "bytes",
            "old_snapshot_bytes",
            "files_awaiting_deletion",
            "last_state",
            "last_statistic",
            "catalog_entities",
            "schema_version",
        }
    ),
    "tokens": frozenset({"active_by_role"}),
}
# The only nested values: section, key -> allowed names (None: any name, e.g. roles).
_MAPS: dict[tuple[str, str], frozenset[str] | None] = {
    ("config", "analysis"): frozenset(s.key for s in SPECS),
    ("config", "retention"): frozenset(s.key for s in RETENTION_SPECS),
    ("tokens", "active_by_role"): None,
}


class BundleError(ValueError):
    """The bundle holds a key outside the allowlist (a bug, never shipped)."""


def check(bundle: dict[str, Any]) -> dict[str, Any]:
    """Refuses any key outside :data:`FIELDS` and any value that is not a short scalar
    (counts per role and the settings maps are the only nested values); returns the
    bundle unchanged."""
    _keys("", bundle)
    for section, value in bundle.items():
        if section not in FIELDS:  # format, created_at
            _scalar(section, value)
            continue
        if not isinstance(value, dict):
            raise BundleError(f"{section}: not a section")
        _keys(section, value)
        for key, leaf in value.items():
            if (section, key) in _MAPS:
                if not isinstance(leaf, dict):
                    raise BundleError(f"{section}.{key}: not a map")
                allowed = _MAPS[section, key]
                if allowed is not None and (extra := set(leaf) - allowed):
                    raise BundleError(f"{section}.{key}: not allowed {sorted(extra)}")
                for name, item in leaf.items():
                    _scalar(f"{section}.{key}.{name}", item)
                    if section == "tokens" and not (isinstance(item, int) and _full(_ROLE, name)):
                        raise BundleError("tokens: only counts per xomtra role")
            else:
                _scalar(f"{section}.{key}", leaf)
                shape = _SHAPES.get((section, key))
                if shape is not None and leaf is not None and not shape(leaf):
                    raise BundleError(f"{section}.{key}: not of the expected form")
    return bundle


# Values from outside (Home Assistant, the access store) must also have a fixed shape.
_VERSION = re.compile(r"[0-9][0-9A-Za-z.+-]{0,31}")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_ROLE = re.compile(r"xomtra\.[A-Za-z][A-Za-z0-9_-]{0,31}")
_SENTENCES = frozenset(sentence for _, sentence in status.EXPLANATIONS) | {status.FALLBACK}
_SHAPES: dict[tuple[str, str], Callable[[object], bool]] = {
    ("home_assistant", "error"): lambda v: v in _SENTENCES,
    ("home_assistant", "error_type"): lambda v: _full(_IDENTIFIER, v),
    ("home_assistant", "version"): lambda v: _full(_VERSION, v),
}


def _full(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _scalar(where: str, value: object) -> None:
    if not isinstance(value, bool | int | float | str | None):
        raise BundleError(f"{where}: only plain values")
    if isinstance(value, str) and len(value) > MAX_TEXT:
        raise BundleError(f"{where}: text longer than {MAX_TEXT}")


def _keys(section: str, value: dict[str, Any]) -> None:
    if extra := set(value) - FIELDS[section]:
        raise BundleError(f"{section or 'bundle'}: not allowed {sorted(extra)}")


def address_class(url: str | None) -> str:
    """What kind of address Home Assistant has, never the address itself."""
    try:
        host = urlparse(url).hostname if url else None
    except ValueError:  # e.g. an unclosed IPv6 bracket
        host = None
    if not host or host == "supervisor":
        return host or ("unparseable" if url else "none")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if host == "localhost":
            return "loopback"
        return "local-name" if host.lower().endswith(_LOCAL_SUFFIXES) else "name"
    if ip.is_loopback:
        return "loopback"
    return "public" if ip.is_global else "private"


def _mib(n: int | None) -> int | None:
    return None if n is None else n // 2**20


def _memory_total() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _memory_limit() -> int | None:
    """The cgroup limit of this container (v2, then v1); None without one."""
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = Path(path).read_text().strip()
        except OSError:
            continue
        if raw.isdigit() and int(raw) < 2**60:
            return int(raw)
        return None
    return None


def _environment(app: AdminApp) -> dict[str, Any]:
    settings = app.settings
    env: dict[str, Any] = {
        "memory_total_mib": _mib(_memory_total()),
        "memory_limit_mib": _mib(_memory_limit()),
        "cpus": os.cpu_count(),
        "access_mode": settings.access_mode,
        "auth_mode": settings.auth_mode,
    }
    path = settings.lake_data_path or settings.disk_path
    if path:
        try:
            usage = shutil.disk_usage(path)
            env["disk_free_gib"] = round(usage.free / 2**30, 1)
            env["disk_total_gib"] = round(usage.total / 2**30, 1)
        except OSError:
            pass
    try:
        zone = settings.time_zone()
        env["time_zone"], env["time_zone_source"] = zone.name, zone.source
    except Exception:  # a diagnostic must not fail on one source
        env["time_zone"] = None
    return env


def _config(app: AdminApp) -> dict[str, Any]:
    """The settings changed in the admin GUI (a stored value wins; the others are the
    ingest's environment or default, which the admin GUI does not know)."""
    if app.analysis is None:
        raise LookupError("no settings store")
    stored = {k: c.value for k, c in app.analysis.current().items()}
    return {
        name: {s.key: stored[s.key] for s in specs if s.key in stored}
        for name, specs in (("analysis", SPECS), ("retention", RETENTION_SPECS))
    }


async def _home_assistant(app: AdminApp) -> dict[str, Any]:
    conn = await asyncio.to_thread(app.ha.get)
    url = conn.url if conn else None
    ha = await status.ha_status(url, conn.token if conn else None)
    out: dict[str, Any] = {"configured": bool(ha.get("configured")), "address": address_class(url)}
    if out["configured"]:
        out["reachable"] = bool(ha.get("ok"))
        if not ha.get("ok"):
            # Only a fixed sentence of status.explain and a bare exception name.
            error = ha.get("error")
            out["error"] = error if error in _SENTENCES else status.FALLBACK
            if _full(_IDENTIFIER, ha.get("error_type")):
                out["error_type"] = ha["error_type"]
        if _full(_VERSION, ha.get("version")):
            out["version"] = ha["version"]
        for key in ("areas", "devices", "entities"):
            if isinstance(ha.get(key), int):
                out[key] = ha[key]
    return out


def _lake(app: AdminApp) -> dict[str, Any]:
    if app.data is None:
        return {}
    overview = status.lake_overview(app.data)
    out: dict[str, Any] = {
        "bytes": overview.get("lake_bytes"),
        "old_snapshot_bytes": overview.get("old_snapshot_bytes"),
        "files_awaiting_deletion": overview.get("files_awaiting_deletion"),
        "last_state": overview.get("last_state"),
        "last_statistic": overview.get("last_statistic"),
    }
    with app.data.trusted_cursor() as cur:
        try:
            row = cur.execute("SELECT count(*) FROM lake.catalog.entity").fetchone()
            out["catalog_entities"] = int(row[0]) if row else 0
        except duckdb.Error:
            out["catalog_entities"] = None
        try:
            out["schema_version"] = lake_schema.current_version(cur, "lake")
        except duckdb.Error:
            out["schema_version"] = None
    return out


def _tokens(app: AdminApp) -> dict[str, Any]:
    if app.tokens is None:  # public mode: no personal tokens
        raise LookupError("no token store")
    now = datetime.now(UTC)
    active = Counter(t.role for t in app.tokens.list() if t.active(now))
    return {"active_by_role": dict(sorted(active.items()))}


def _version(app: AdminApp) -> dict[str, Any]:
    return {
        "xomtra": __version__,
        "edition": str(edition_from_env()),
        "install": "addon" if app.settings.auth_mode == "ingress" else "compose",
        "arch": platform.machine(),
        "python": platform.python_version(),
        "duckdb": duckdb.__version__,
    }


async def collect(app: AdminApp) -> dict[str, Any]:
    """The bundle; each section that fails is left empty rather than failing it all."""
    bundle: dict[str, Any] = {
        "format": FORMAT,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    parts: tuple[tuple[str, Callable[[], Awaitable[dict[str, Any]]]], ...] = (
        ("version", functools.partial(asyncio.to_thread, _version, app)),
        ("environment", functools.partial(asyncio.to_thread, _environment, app)),
        ("config", functools.partial(asyncio.to_thread, _config, app)),
        ("home_assistant", functools.partial(_home_assistant, app)),
        ("lake", functools.partial(asyncio.to_thread, _lake, app)),
        ("tokens", functools.partial(asyncio.to_thread, _tokens, app)),
    )
    for name, part in parts:
        try:
            bundle[name] = await part()
        except Exception as err:  # "unavailable" is itself a diagnosis
            # Only the class: a message may hold an address or a token.
            logger.warning("Diagnostics: section %s unavailable (%s)", name, type(err).__name__)
            bundle[name] = {}
    return check(bundle)


def filename(bundle: dict[str, Any]) -> str:
    date = str(bundle["created_at"])[:10]
    return FILENAME.format(version=bundle.get("version", {}).get("xomtra", "unknown"), date=date)
