"""Entry point: ``xomtra-admin`` (admin GUI, behind Caddy under /admin or HA Ingress).

``xomtra-admin setup-link`` prints a one-time link to the terminal and exits (ADR 077,
ADR 098 N4): the setup link while Home Assistant is not connected
(``docker compose up -d && docker compose exec admin xomtra-admin setup-link``), with
Entra ID the sign-in that makes the first admin of xomtra while there is none
(``--force``: also when there is one, e.g. after the last admin left).
"""

from __future__ import annotations

import logging
import sys

import uvicorn

from hacore.lake import LakeSettings
from xomtra_mcp.access import ADMIN, AccessStoreError, PostgresAccessStore
from xomtra_mcp.admin.app import AdminApp
from xomtra_mcp.admin.bootstrap import ADMIN as ADMIN_CODE
from xomtra_mcp.admin.bootstrap import SETUP, BootstrapError, PostgresBootstrapStore, Purpose
from xomtra_mcp.admin.config import PREFIX, AdminSettings
from xomtra_mcp.admin.setup import admin_url, log_admin_link, log_setup_link, setup_url
from xomtra_mcp.audit import AuditSink, LogAuditSink, PostgresAuditSink
from xomtra_mcp.data import DataAccess

logger = logging.getLogger("xomtra_mcp.admin")


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "setup-link" and set(args[1:]) <= {"--force"}:
        raise SystemExit(print_setup_link(AdminSettings(), force="--force" in args))
    if args:
        raise SystemExit("usage: xomtra-admin [setup-link [--force]]")
    settings = AdminSettings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    data = None
    try:
        data = DataAccess.from_settings(
            LakeSettings.from_env(), timezone=lambda: settings.time_zone().name
        )
    except ValueError as err:
        logger.warning("Lake pages disabled: %s", err)
    dsn = settings.audit_dsn
    audit: AuditSink = PostgresAuditSink(dsn) if dsn else LogAuditSink()
    app = AdminApp(settings, data=data, audit=audit).build()
    _announce_setup(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.admin_port,
        # Behind Ingress the peer address itself is checked (only the Supervisor's
        # proxy), so X-Forwarded-For must not replace it.
        proxy_headers=settings.auth_mode != "ingress",
        forwarded_allow_ips="*",
        log_level=settings.log_level.lower(),
        server_header=False,
    )


def _needs_setup(settings: AdminSettings) -> bool:
    resolver = settings.ha_resolver()
    return resolver.storable and resolver.get() is None


def _has_entra_admin(settings: AdminSettings) -> bool:
    dsn = settings.audit_dsn
    if not dsn:
        return True
    try:
        users = PostgresAccessStore(dsn).entra_users()
    except AccessStoreError:
        return True  # unknown: no code into the log
    return any(u.role == ADMIN and u.is_active for u in users)


def _issue(settings: AdminSettings, purpose: Purpose) -> str | None:
    dsn = settings.audit_dsn
    if not dsn:
        return None
    try:
        store = PostgresBootstrapStore(dsn)
        return store.issue(purpose)
    except BootstrapError:
        logger.warning("No one-time code: the database is unavailable")
        return None


def _base(settings: AdminSettings) -> str:
    return str(settings.base_url or "https://<address-of-this-server>")


def _announce_setup(settings: AdminSettings) -> None:
    """Logs a one-time link while nothing is set up yet (ADR 077, ADR 098 N4)."""
    if _needs_setup(settings):
        code = _issue(settings, SETUP)
        if code is not None:
            log_setup_link(setup_url(_base(settings), PREFIX, code))
    elif settings.auth_mode == "entra" and not _has_entra_admin(settings):
        code = _issue(settings, ADMIN_CODE)
        if code is not None:
            log_admin_link(admin_url(_base(settings), PREFIX, code))


def print_setup_link(settings: AdminSettings, *, force: bool = False) -> int:
    """``xomtra-admin setup-link``: a new one-time link on stdout."""
    base = _base(settings).rstrip("/")
    if _needs_setup(settings):
        code = _issue(settings, SETUP)
        if code is None:
            print("The database of xomtra is not reachable; try again in a moment.")
            return 1
        print(
            "Finish the setup of xomtra in a browser on your network (the link works once,"
            " for 24 hours):\n\n"
            f"    {setup_url(base, PREFIX, code)}\n\n"
            "The browser warns about the certificate of xomtra's own certificate authority;"
            " continue to the page (see docs/setup/docker.md)."
        )
        return 0
    if settings.auth_mode == "entra" and (force or not _has_entra_admin(settings)):
        code = _issue(settings, ADMIN_CODE)
        if code is None:
            print("The database of xomtra is not reachable; try again in a moment.")
            return 1
        print(
            "Sign in with the Entra account that should manage xomtra through this link"
            " (it works once, for 24 hours); that account becomes xomtra.Admin:\n\n"
            f"    {admin_url(base, PREFIX, code)}"
        )
        return 0
    account = "Entra ID" if settings.auth_mode == "entra" else "Home Assistant"
    print(f"xomtra is set up. Sign in to the admin GUI at {base}{PREFIX}/ with your {account}.")
    return 0


if __name__ == "__main__":
    main()
