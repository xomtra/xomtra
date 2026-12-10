"""Internal secrets of the compose edition in a volume (ADR 077).

``python -m hacore.secrets_init`` runs as the one-shot service ``secrets-init`` on
every ``docker compose up``, before everything else:

- first start: generates every internal password and key into ``master.env`` of the
  secrets volume (root only). An installation that still has them in ``.env`` (ADR 061,
  ``init-env.sh``) passes them in the environment and they are taken over instead, so
  that the Postgres roles and the S3 keys keep matching;
- later starts: keeps every value, only adds keys introduced by a newer version;
- every start: writes one file per consumer with only the values it needs, under the
  variable names it reads, owned by the user it runs as and readable only by it
  (mode 0400; MCP and admin have their own uid, ADR 107 point 5). Non-secret values
  derived at start (the server's address in the LAN)
  go there too.

The services read their file with :func:`load_env` (``XOMTRA_SECRETS_FILE``), which
the packages call on import, so ``docker compose exec`` sees the values as well.
Postgres reads ``postgres.password`` (``POSTGRES_PASSWORD_FILE``) and the shell based
helpers source their ``*.env`` file.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import secrets
import shlex
import socket
import string
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from hacore import reach

logger = logging.getLogger(__name__)

ENV_VAR = "XOMTRA_SECRETS_FILE"
DEFAULT_DIR = Path("/secrets")
MASTER = "master.env"
ALPHABET = string.ascii_letters + string.digits

# Every internal secret; the names are those of .env before ADR 077, so that an existing
# .env can be taken over as is. XOMTRA_SETTINGS_KEY encrypts the Home Assistant token in
# Postgres (ADR 077).
KEYS = (
    "POSTGRES_PASSWORD",
    "DUCKLAKE_PG_PASSWORD",
    # Read-only catalog role and S3 identity of the MCP server (ADR 107 point 2).
    "DUCKLAKE_READER_PG_PASSWORD",
    "OPS_PG_PASSWORD",
    "AUDIT_PG_PASSWORD",
    "AUDIT_ADMIN_PG_PASSWORD",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
    "S3_READ_ACCESS_KEY",
    "S3_READ_SECRET_KEY",
    "XOMTRA_JWT_SIGNING_KEY",
    "XOMTRA_ADMIN_SESSION_KEY",
    "XOMTRA_SETTINGS_KEY",
)
# Values the generator of init-env.sh and .env.example used as "not set".
PLACEHOLDERS = {"", "change-me"}

UID_ROOT = 0
UID_POSTGRES = 999  # postgres image
UID_XOMTRA = 10001  # USER of the xomtra-mcp and xomtra-ingest images: ingest, worker
UID_CADDY = 10002  # xomtra-caddy image
# Own users of the services that face clients (ADR 107 point 5): each reads only its own
# file of the volume, so MCP cannot read the settings key or the admin keys. Set by
# `user:` in compose.yaml (test_secretstore checks they match).
UID_MCP = 10003
UID_ADMIN = 10004

#: Data volumes whose service got its own uid (ADR 107 point 5), where secrets-init mounts
#: them -> owner. Installations before that have them owned by UID_XOMTRA.
OWNED_VOLUMES = {Path("/volumes/mcp-data"): UID_MCP}

_LAKE = {
    "XOMTRA_LAKE_PG_PASSWORD": "DUCKLAKE_PG_PASSWORD",
    "XOMTRA_S3_ACCESS_KEY": "S3_ACCESS_KEY",
    "XOMTRA_S3_SECRET_KEY": "S3_SECRET_KEY",
}
# The MCP server only reads the lake (ADR 107 point 2): the catalog role ducklake_reader
# (SELECT only, XOMTRA_LAKE_PG_USER) and an S3 identity with Read and List only.
_LAKE_READ = {
    "XOMTRA_LAKE_PG_PASSWORD": "DUCKLAKE_READER_PG_PASSWORD",
    "XOMTRA_S3_ACCESS_KEY": "S3_READ_ACCESS_KEY",
    "XOMTRA_S3_SECRET_KEY": "S3_READ_SECRET_KEY",
}


@dataclass(frozen=True, slots=True)
class Consumer:
    """One file of the volume: variable name -> master key, and its owner."""

    name: str
    uid: int
    values: Mapping[str, str]
    # Derived, non-secret values (see :func:`derived`) this consumer gets.
    derived: tuple[str, ...] = ()


CONSUMERS = (
    Consumer(
        "postgres-init",
        UID_POSTGRES,
        {
            "PGPASSWORD": "POSTGRES_PASSWORD",
            "DUCKLAKE_PASSWORD": "DUCKLAKE_PG_PASSWORD",
            "DUCKLAKE_READER_PASSWORD": "DUCKLAKE_READER_PG_PASSWORD",
            "OPS_PASSWORD": "OPS_PG_PASSWORD",
            "AUDIT_PASSWORD": "AUDIT_PG_PASSWORD",
            "AUDIT_ADMIN_PASSWORD": "AUDIT_ADMIN_PG_PASSWORD",
        },
    ),
    Consumer(
        "seaweedfs",
        UID_ROOT,
        {
            "S3_ACCESS_KEY": "S3_ACCESS_KEY",
            "S3_SECRET_KEY": "S3_SECRET_KEY",
            "S3_READ_ACCESS_KEY": "S3_READ_ACCESS_KEY",
            "S3_READ_SECRET_KEY": "S3_READ_SECRET_KEY",
        },
    ),
    Consumer(
        "mcp",
        UID_MCP,
        {
            **_LAKE_READ,
            "XOMTRA_AUDIT_PG_PASSWORD": "AUDIT_PG_PASSWORD",
            "XOMTRA_JWT_SIGNING_KEY": "XOMTRA_JWT_SIGNING_KEY",
            # No XOMTRA_SETTINGS_KEY: the MCP server, exposed to the internet in the
            # public mode, cannot decrypt the stored Home Assistant token (ADR 098).
        },
        ("XOMTRA_BASE_URL",),
    ),
    Consumer(
        "admin",
        UID_ADMIN,
        {
            **_LAKE,
            "XOMTRA_AUDIT_ADMIN_PASSWORD": "AUDIT_ADMIN_PG_PASSWORD",
            "XOMTRA_ADMIN_SESSION_KEY": "XOMTRA_ADMIN_SESSION_KEY",
            "XOMTRA_SETTINGS_KEY": "XOMTRA_SETTINGS_KEY",
        },
        ("XOMTRA_BASE_URL",),
    ),
    Consumer(
        "ingest",
        UID_XOMTRA,
        {
            **_LAKE,
            "XOMTRA_OPS_PG_PASSWORD": "OPS_PG_PASSWORD",
            "XOMTRA_SETTINGS_KEY": "XOMTRA_SETTINGS_KEY",
        },
    ),
    Consumer("caddy", UID_CADDY, {}, ("XOMTRA_LOCAL_HOST",)),
)


def generate(length: int = 40) -> str:
    """Random [A-Za-z0-9]: safe in env files, URLs and libpq strings."""
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def parse(text: str) -> dict[str, str]:
    """``KEY=value`` lines as :func:`render` writes them (values in POSIX shell quoting).

    Generated values are [A-Za-z0-9], but a value taken over from an older .env may hold
    any character, and the shell based services source these files.
    """
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        out[key.strip()] = "".join(shlex.split(value)) if value else ""
    return out


def render(values: Mapping[str, str]) -> str:
    for key, value in values.items():
        if "\n" in value or "\n" in key:
            raise ValueError(f"{key}: line break in value")
    return "".join(f"{k}={shlex.quote(v)}\n" for k, v in values.items())


def resolve_master(
    existing: Mapping[str, str], env: Mapping[str, str]
) -> tuple[dict[str, str], list[str]]:
    """Master values and a log of what happened to each key.

    Kept values win; a missing key is taken from the environment (an existing .env)
    or generated.
    """
    master = {k: v for k, v in existing.items() if v not in PLACEHOLDERS}
    notes: list[str] = []
    for key in KEYS:
        offered = (env.get(key) or "").strip()
        if key in master:
            if offered not in PLACEHOLDERS and offered != master[key]:
                notes.append(f"{key}: kept the stored value, the one in .env is ignored")
            continue
        if offered not in PLACEHOLDERS:
            master[key] = offered
            notes.append(f"{key}: taken over from .env")
        else:
            master[key] = generate()
            notes.append(f"{key}: generated")
    return master, notes


def detect_host_address() -> str | None:
    """The host's own address in the LAN (the source address of its default route).

    ``secrets-init`` runs in the host's network namespace for this; no packet is sent.
    """
    for target in ("192.0.2.1", "2001:db8::1"):
        family = socket.AF_INET6 if ":" in target else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as s:
                s.connect((target, 9))
                address = str(s.getsockname()[0])
        except OSError:
            continue
        if address and not address.startswith(("127.", "::1", "0.")):
            return address
    return None


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def derived(env: Mapping[str, str], detected: str | None) -> dict[str, str]:
    """Non-secret values computed at start, unless set in .env (ADR 077 point 2).

    Local access (the default) needs the name or address clients use; without one in
    .env, the host's LAN address is used.
    """
    mode = reach.from_env(env) or "local"
    out: dict[str, str] = {}
    if mode == "local":
        host = (env.get("XOMTRA_LOCAL_HOST") or "").strip() or (detected or "")
        if host and not (env.get("XOMTRA_LOCAL_HOST") or "").strip():
            out["XOMTRA_LOCAL_HOST"] = host
    else:
        host = (env.get("XOMTRA_PUBLIC_HOST") or "").strip()
    base = (env.get("XOMTRA_BASE_URL") or "").strip()
    if not base and host:
        out["XOMTRA_BASE_URL"] = f"https://{_url_host(host)}"
    return out


def _write(path: Path, text: str, uid: int, mode: int = 0o400) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    if os.geteuid() == 0:
        os.chown(tmp, uid, uid)
    tmp.chmod(mode)
    tmp.replace(path)


def init(
    directory: Path = DEFAULT_DIR,
    env: Mapping[str, str] | None = None,
    detected: str | None = None,
) -> dict[str, str]:
    """Creates or completes the volume; returns the master values."""
    e = os.environ if env is None else env
    directory.mkdir(parents=True, exist_ok=True)
    master_file = directory / MASTER
    existing = parse(master_file.read_text(encoding="utf-8")) if master_file.exists() else {}
    master, notes = resolve_master(existing, e)
    if master != existing:
        _write(master_file, render(master), UID_ROOT, 0o600)
    for note in notes:
        logger.info("%s", note)
    extra = derived(e, detected)
    for c in CONSUMERS:
        values = {var: master[key] for var, key in c.values.items()}
        values.update({k: v for k, v in extra.items() if k in c.derived})
        _write(directory / f"{c.name}.env", render(values), c.uid)
    _write(directory / "postgres.password", master["POSTGRES_PASSWORD"] + "\n", UID_POSTGRES)
    if "XOMTRA_LOCAL_HOST" in extra:
        logger.info("Address of this server in the LAN: %s", extra["XOMTRA_LOCAL_HOST"])
    return master


#: Consumers whose file the Home Assistant add-on writes, and their owners there (ADR 107
#: point 3): the worker reads the one of the ingest. The admin GUI runs as the worker,
#: because it may wipe the lake the worker writes (ADR 096) and DuckDB creates the lake's
#: directories 0755; both hold the Supervisor's token anyway. The MCP server has its own
#: uid. Postgres reads secrets.env itself (root, init).
ADDON_OWNERS = {"ingest": UID_XOMTRA, "mcp": UID_MCP, "admin": UID_XOMTRA}
ADDON_CONSUMERS = tuple(ADDON_OWNERS)


def addon(master_file: Path, directory: Path) -> None:
    """The add-on's files per service, from its ``secrets.env`` (ADR 107 point 3).

    The same consumers and mode as in compose, owned by the user of the service in the
    add-on (:data:`ADDON_OWNERS`), so the MCP server reads only its own secrets. The
    add-on has no object storage and no settings key: a value whose master key is
    missing is left out. Written on every start (as root).
    """
    master = parse(master_file.read_text(encoding="utf-8"))
    directory.mkdir(mode=0o711, parents=True, exist_ok=True)
    directory.chmod(0o711)
    for c in CONSUMERS:
        if c.name in ADDON_CONSUMERS:
            values = {var: master[key] for var, key in c.values.items() if key in master}
            _write(directory / f"{c.name}.env", render(values), ADDON_OWNERS[c.name])


def _ids(name: str | Path, dir_fd: int | None = None) -> tuple[int, int]:
    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    return st.st_uid, st.st_gid


#: A path that vanished or changed type while being walked (a spill file or directory
#: of an MCP server still running): skipped, the walk is idempotent.
_VANISHED = (FileNotFoundError, NotADirectoryError)
_WALK_ATTEMPTS = 3


def _raise(err: OSError) -> None:
    # A directory that cannot be listed would leave its files with the old owner: fail
    # (secrets-init exits, nothing starts) instead of a silent partial migration. Only a
    # directory that vanished meanwhile is skipped.
    if not isinstance(err, _VANISHED):
        raise err


def _own_tree(root: Path, uid: int, changed: list[Path]) -> None:
    if _ids(root) != (uid, uid):
        os.chown(root, uid, uid, follow_symlinks=False)
        changed.append(root)
    for dirpath, dirnames, filenames, dirfd in os.fwalk(
        root, follow_symlinks=False, onerror=_raise
    ):
        for name in [*dirnames, *filenames]:
            try:
                if _ids(name, dirfd) != (uid, uid):
                    os.chown(name, uid, uid, dir_fd=dirfd, follow_symlinks=False)
                    changed.append(Path(dirpath) / name)
            except _VANISHED:
                continue


def own_volumes(volumes: Mapping[Path, int] = OWNED_VOLUMES) -> list[Path]:
    """Gives each data volume (all its files) to the uid of its service; returns the
    changed paths. Only as root and only where the owner differs, so later starts
    touch nothing (migration of ADR 107 point 5).

    Walks with directory file descriptors and never follows a symlink (a link is
    changed itself, not its target), so a path swapped for a link during the walk
    cannot lead outside the volume. A path that vanishes or changes type meanwhile (a
    spill file or directory of a still running old MCP) is skipped; when os.fwalk
    itself trips over such a change, the idempotent walk is repeated a few times. A
    directory that cannot be listed fails the run."""
    changed: list[Path] = []
    if os.geteuid() != 0:
        logger.warning("Not root: owners of the data volumes are left as they are")
        return changed
    for root, uid in volumes.items():
        if root.is_symlink() or not root.is_dir():
            logger.warning("%s is not mounted: its owner is left as it is", root)
            continue
        for attempt in range(_WALK_ATTEMPTS):
            try:
                _own_tree(root, uid, changed)
                break
            except _VANISHED:
                if attempt == _WALK_ATTEMPTS - 1:
                    raise
    return list(dict.fromkeys(changed))  # a repeated walk lists a path once


def load_env(environ: os._Environ[str] | dict[str, str] | None = None) -> list[str]:
    """Puts the values of ``$XOMTRA_SECRETS_FILE`` into the environment (if set).

    The file wins over the environment: it holds what ``secrets-init`` decided for this
    start. Returns the names that were set. A file that cannot be read is an error only
    when the variable is set, so nothing changes outside compose.
    """
    env = os.environ if environ is None else environ
    path = env.get(ENV_VAR)
    if not path:
        return []
    try:
        values = parse(Path(path).read_text(encoding="utf-8"))
    except OSError as err:
        print(f"xomtra: cannot read {ENV_VAR}={path}: {err}", file=sys.stderr)
        return []
    for key, value in values.items():
        env[key] = value
    return list(values)


#: Names a secrets directory holds besides the consumers' files (compose).
_OTHER_SECRET_FILES = (MASTER, "postgres.password")


def readable_foreign_files(environ: Mapping[str, str] | None = None) -> list[Path]:
    """Secrets files next to ``$XOMTRA_SECRETS_FILE`` that this process can read but are
    not its own (ADR 107 points 3 and 5). An exposed service refuses to start when this
    is not empty, instead of running with another service's keys after a wrong uid or
    mode. Checks every known name (the add-on's directory is 0711, so it cannot be
    listed) and whatever else a listing shows; a link counts by its target. Without the
    variable (no secrets file: development, the VM) there is nothing to check.
    """
    env = os.environ if environ is None else environ
    path = env.get(ENV_VAR)
    if not path:
        return []
    own = Path(path)
    names = {f"{c.name}.env" for c in CONSUMERS} | set(_OTHER_SECRET_FILES)
    with contextlib.suppress(OSError):
        names |= {p.name for p in own.parent.iterdir()}
    names.discard(own.name)
    return [
        p for p in (own.parent / n for n in sorted(names)) if p.is_file() and os.access(p, os.R_OK)
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m hacore.secrets_init")
    sub = parser.add_subparsers(dest="command", required=True)
    p_init = sub.add_parser("init", help="create or complete the secrets volume")
    p_init.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    p_addon = sub.add_parser("addon", help="files per service of the Home Assistant add-on")
    p_addon.add_argument("master", type=Path)
    p_addon.add_argument("dir", type=Path)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="secrets-init: %(message)s")
    if args.command == "init":
        init(args.dir, detected=detect_host_address())
        if changed := own_volumes():
            logger.info("Owner of %d paths of data volumes set to their service", len(changed))
        logger.info("Secrets are in place.")
    elif args.command == "addon":
        addon(args.master, args.dir)
    return 0
