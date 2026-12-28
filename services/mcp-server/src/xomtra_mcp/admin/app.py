"""Admin GUI web app (Starlette), mounted by Caddy under ``/admin`` (ADR 041).

Access: Caddy lets ``/admin`` through only from ``ADMIN_CIDR``; the app then requires
a sign-in (Entra ID, or a Home Assistant account with ``XOMTRA_AUTH_MODE=ha``, ADR 053)
with the role ``xomtra.Admin``. In the local access mode it also issues and revokes the
personal tokens of MCP clients and offers the Claude Desktop extension (ADR 056/059).
``/admin/auth/check`` answers Caddy's ``forward_auth`` for the Dagster UI under
``/admin/dagster/``. Every page view, sign-in
and refused sign-in is written to the audit table.

In the Home Assistant add-on (``XOMTRA_AUTH_MODE=ingress``, ADR 070) the GUI sits behind
HA Ingress instead: Home Assistant signs the user in, see :class:`RequestView`.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import shutil
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import duckdb
import httpx2
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from hacore import ha_instance, lake
from hacore.analysis_settings import (
    BY_KEY,
    REMOVED_KEYS,
    RETENTION_BY_KEY,
    RETENTION_SPECS,
    SPECS,
    Spec,
    Value,
)
from hacore.confidence import NO_PRESENCE
from hacore.data_account import DataAccountAdminError, DataAccountError
from hacore.ha_connection import HAConnection, StoreError, normalize_url, seal, unseal
from hacore.ha_connection import save as save_connection
from hacore.ha_instance import Identity, InstanceStoreError
from hacore.migrations import lake as lake_schema
from xomtra_mcp import __version__
from xomtra_mcp.access import (
    ADMIN,
    DIRECTORY_FRESH,
    DIRECTORY_WARN,
    PAIRING_CODE,
    PENDING_HOURS,
    READER,
    SETUP_CODE,
    AccessStore,
    AccessStoreError,
    DirectoryEntry,
    LastAdminError,
    MemoryAccessStore,
    PostgresAccessStore,
    RoleChangeRefused,
    principal,
)
from xomtra_mcp.admin import bootstrap, diagnostics, i18n, setup, status, view
from xomtra_mcp.admin.analysis import (
    FINDING_TYPES,
    Change,
    Limits,
    PostgresSettingsStore,
    SettingsStore,
    SettingsStoreError,
    current_findings,
    fixed_window_over_safe,
    run_confidence,
    run_limits,
)
from xomtra_mcp.admin.answers import AnswersPage
from xomtra_mcp.admin.bootstrap import (
    BootstrapError,
    BootstrapStore,
    MemoryBootstrapStore,
    PostgresBootstrapStore,
)
from xomtra_mcp.admin.config import PREFIX, AdminSettings
from xomtra_mcp.admin.drops import (
    DROP_PATH,
    Acknowledged,
    acknowledged_html,
    current_drops,
    drops_html,
    find,
    open_drops,
)
from xomtra_mcp.admin.html import (
    BACKUP_DOCS,
    CSS,
    cards,
    e,
    fmt,
    oauth_flow,
    out_link,
    page,
    table,
    token_flow,
)
from xomtra_mcp.admin.instance import (
    BACKUP_CHOICES,
    RESET_GRACE,
    AdminInstanceStore,
    PostgresAdminInstanceStore,
    ResetFlow,
    ResetRunningError,
    Target,
    confirmed,
)
from xomtra_mcp.admin.instance import PATH as INSTANCE_PATH
from xomtra_mcp.admin.instance import RESET_PATH as INSTANCE_RESET_PATH
from xomtra_mcp.admin.instance import TITLE as INSTANCE_TITLE
from xomtra_mcp.admin.limits import (
    SEASON_ANOMALIES,
    UNREPORTED_ANOMALIES,
    limits_html,
    over_safe_html,
)
from xomtra_mcp.admin.news import NewsJob, build_job, card_store, news_edition
from xomtra_mcp.admin.news_card import CHECK_PATH as NEWS_CHECK_PATH
from xomtra_mcp.admin.news_card import PATH as NEWS_PATH
from xomtra_mcp.admin.news_card import NewsCard
from xomtra_mcp.admin.oidc import EntraOIDC, LoginError, LoginTransaction
from xomtra_mcp.admin.reader import PATH as READER_PATH
from xomtra_mcp.admin.reader import ROLE_PATH as READER_ROLE_PATH
from xomtra_mcp.admin.reader import ReaderPage
from xomtra_mcp.admin.session import Signer
from xomtra_mcp.admin.time_zone import PATH as TIME_ZONE_PATH
from xomtra_mcp.admin.time_zone import TimeZoneSection
from xomtra_mcp.admin.view import View, prefix
from xomtra_mcp.answer_sets import AnswerSetStore, PostgresAnswerSetStore
from xomtra_mcp.audit import AuditError, AuditRecord, AuditSink, LogAuditSink
from xomtra_mcp.data import KNOWN_VIEWS, DataAccess
from xomtra_mcp.desktop import FILENAME as MCPB_FILENAME
from xomtra_mcp.desktop import build_mcpb, is_ca_pem
from xomtra_mcp.freshness import Freshness, Part
from xomtra_mcp.ha_auth import (
    NO_TWO_FACTOR_HINT,
    DirectoryUser,
    HAUser,
    HAUserDirectory,
    HomeAssistantLogin,
    RoleMap,
    roles_for,
)
from xomtra_mcp.ha_auth import LoginError as HALoginError
from xomtra_mcp.platforms import LOOPBACK, host_name
from xomtra_mcp.platforms import label as platform_label
from xomtra_mcp.policy import Access, Policy
from xomtra_mcp.reader_filter import (
    PostgresReaderFilterStore,
    ReaderFilterStore,
)
from xomtra_mcp.tokens import PostgresTokenStore, TokenStore, TokenStoreError, expiry

logger = logging.getLogger(__name__)

# How often HA's user directory is recorded for the Claude connector (ADR 098).
DIRECTORY_SECONDS = 300
SESSION_COOKIE = "xomtra_admin"
TX_COOKIE = "xomtra_admin_tx"
SIGNED_OUT_PATH = "/signed-out"
# Set at sign-out, removed at the next sign-in: while it is there, only a deliberate
# sign-in (the link on the page Signed out) goes on to the identity provider, so opening
# any page of the GUI does not sign the browser in again through Entra ID's own session.
SIGNED_OUT_COOKIE = "xomtra_admin_out"
SIGNED_OUT_SECONDS = 30 * 24 * 3600
KINDS = ("measurement", "counter", "binary", "enum", "event", "text", "unknown")
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; form-action "
    "'self' https://login.microsoftonline.com",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
}
# Fonts, icon and theme script of the GUI (xomtra.com look); a fixed allowlist.
STATIC = Path(__file__).parent / "static"
STATIC_TYPES = {
    "Geist-Variable.woff2": "font/woff2",
    "GeistMono-Variable.woff2": "font/woff2",
    "favicon.svg": "image/svg+xml",
    "tips.json": "application/json",
    "ui.js": "text/javascript",
}
TOKEN_ROLES = (READER, ADMIN)
# Who may open what (ADR 097 B7): every route names its roles, the default is Admin only.
ADMIN_ONLY = frozenset({ADMIN})
EVERY_ROLE = frozenset({ADMIN, READER})

#: What the owner reads after a refused confirmation (access.session_confirm).
CONFIRM_REFUSED: dict[str, str] = {
    "wrong_code": "Wrong pairing code. Check the code that the connector showed you.",
    "revoked": "Five wrong pairing codes: the connector was disconnected.",
    "expired": "The connector waited more than an hour. Connect it again.",
    "platform": "The connector's platform is not allowed (page Allowed platforms).",
    "code": "The pairing code has six digits.",
    "unknown_role": "Choose the role xomtra.Reader or xomtra.Admin.",
}
# A foreign connector answers like an unknown one (negative tests #278).
CONFIRM_REFUSED["not_allowed"] = CONFIRM_REFUSED["unknown"] = (
    "Only the owner of a connector or an admin confirms it, and an owner who "
    "is no admin only with their own role. Check your role on the page Users."
)
# Ingress users whose HA user was recorded lately (no database write per request).
INGRESS_SEEN_SECONDS = 300
# HA's user directory behind Ingress: an administrator demoted in HA loses Admin within this.
INGRESS_DIRECTORY_SECONDS = 60
# No token without expiry: at most a year, 90 days by default.
TOKEN_DAYS = (30, 90, 365)
DISMISS_DAYS = (0, 30, 90, 365)
# X-Ingress-Path as Home Assistant sets it: /api/hassio_ingress/<token>
INGRESS_PATH = re.compile(r"/api/hassio_ingress/[A-Za-z0-9_-]{1,128}")
ADMIN_GROUP = "system-admin"
MCP_PORT = 8000  # the add-on's MCP port (config.yaml), when no mcp_url is set


def _token_role(cap: str, user: str | None) -> str:
    """How the table names a token's role (ADR 097 B)."""
    if user is None:
        return (
            f"{e(cap)} <span class=muted>(fixed, no owner: ends 30 days after the upgrade)</span>"
        )
    if cap == ADMIN:
        return "<span class=muted>role of the user</span>"
    return f"{e(cap)} <span class=muted>(at most)</span>"


def _same_address(peer: str, expected: str) -> bool:
    """Compares IP addresses, also an IPv4-mapped IPv6 peer (``::ffff:a.b.c.d``)."""
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return peer == expected
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    try:
        return address == ipaddress.ip_address(expected)
    except ValueError:
        return False


def connection_error(ha: dict[str, Any]) -> str:
    """Why Home Assistant cannot be reached: a sentence, then the technical detail."""
    detail, hint = ha.get("detail"), ha.get("hint")
    return (f"<p class=bad>{e(ha['error'])}</p>" + (f"<p>{e(hint)}</p>" if hint else "")) + (
        f"<p class=muted>Details: <code>{e(detail)}</code></p>" if detail else ""
    )


def data_account_help(ha: dict[str, Any]) -> str:
    """ADR 126 D: the way out when xomtra refused an administrator's token (the reason
    is the connection's error); empty otherwise."""
    if not ha.get("data_admin"):
        return ""
    return (
        "<p>In Home Assistant, create a user without administrator rights, sign in as "
        "that user and create a long-lived access token in its profile (Security). Enter "
        "it on the page Home Assistant, Connection; if the connection is set in .env, "
        "change XOMTRA_HA_TOKEN there and restart xomtra. Until then xomtra collects "
        "nothing new; the stored data stay. Afterwards it loads what Home Assistant "
        "still has in its history (10 days by default).</p>"
    )


def data_account_refused(err: DataAccountError) -> str:
    """The same reason and way out for an account refused after the connection's check."""
    ha = status.failure(err)
    return connection_error(ha) + data_account_help(ha)


def _default_ha_port(url: str) -> str | None:
    """The URL with Home Assistant's port 8123 if it names no port, else None."""
    parts = urlparse(url)
    if parts.port is not None or not parts.hostname:
        return None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return parts._replace(netloc=f"{host}:8123").geturl()


def _same_ha_url(url: str, stored: str) -> bool:
    """Whether a normalized URL from the form is the address of the stored connection.

    Exact match after normalization: another spelling of the same host (a name instead
    of an IP, another port) needs the token again, which is the safe side.
    """
    try:
        return url == normalize_url(stored)
    except ValueError:
        return False


def ha_host(url: str | None) -> str:
    """The FQDN or IP of the connected Home Assistant, shown instead of its version."""
    parts = urlparse(url or "")
    if parts.hostname == "supervisor":  # the add-on reaches Core through the Supervisor
        return "this Home Assistant"
    return parts.hostname or "?"


def lake_size(n: int | None) -> str | None:
    """Size of the lake's data files (DuckLake catalog), in MiB or GiB."""
    if n is None:
        return None
    return f"{n / 2**30:,.1f} GiB" if n >= 2**30 else f"{n / 2**20:,.1f} MiB"


def _url_host(hostname: str) -> str:
    return f"[{hostname}]" if ":" in hostname else hostname


type Handler = Callable[[Request, dict[str, Any]], Awaitable[Response]]


# The add-on keeps the lake out of Home Assistant backups (config.yaml backup_exclude).
# Shown on the page Retention, in the section Data Lake, above the lake's tables.
BACKUP_NOTE = (
    "<p id=backups class='warn loud'>Home Assistant backups do not include xomtra's "
    "analytics. They keep the tokens, the settings and the dismissed findings, but not "
    "the lake: the history, the findings and the weekly summaries, which take tens of "
    "GB. After a restore xomtra starts a new lake and loads the history again from "
    "Home Assistant, only as far back as Home Assistant still keeps it, and computes "
    "the findings again.<span class=more>For a robust setup with backups of the whole "
    "history, run xomtra on its own machine with Docker on Linux and back up that "
    "machine.</span></p>"
)


# The standard (Docker) edition is outside Home Assistant backups altogether.
STANDARD_BACKUP_NOTE = (
    "<p id=backups class='warn loud'>Home Assistant backups do not include xomtra. "
    "Back up the Data Lake yourself, together with the other volumes (Postgres, "
    "secrets, Caddy); without that backup, the history that Home Assistant no longer "
    "keeps is lost for good.<span class=more>How to back up cold or while running: "
    + out_link(BACKUP_DOCS, "Backups of the Docker installation")
    + "</span></p>"
)

# Shown on the page Connect clients: the local access mode only serves clients in the LAN.
CLIENTS_NOTE = (
    "<p class=warn><strong>Which AI assistants can connect</strong>"
    "<span class=more>"
    "This server runs in your local network and accepts personal tokens. "
    "Assistants that run on a computer in this network can use it: Claude Desktop"
    " (the extension below), Claude Code and other MCP clients that send a bearer"
    " token, such as VS Code or Cursor."
    "</span><span class=more>"
    "Assistants that connect from the cloud cannot reach it: claude.ai on the web "
    "and on phones, or ChatGPT. claude.ai can connect only to an installation on "
    "its own virtual machine with a public https:// address and sign-in. ChatGPT "
    "and other cloud assistants are not supported yet."
    "</span></p>"
)

# A connection offered on the setup page waits this long for the answer (ADR 096).
PENDING_TTL = 1800


def _wipe_lake() -> dict[str, Any]:
    """Drop the whole lake and create its schema again (ADR 096, ADR 101)."""
    con = lake.connect(lake.LakeSettings.from_env())
    try:
        result = lake.wipe(con)
        lake.ensure_meta(con)
        lake_schema.migrate(con, lake.LAKE_ALIAS)
        return result
    finally:
        con.close()


def _lake_fingerprint() -> frozenset[str]:
    con = lake.connect(lake.LakeSettings.from_env(), read_only=True)
    try:
        return ha_instance.lake_fingerprint(con)
    finally:
        con.close()


# Opening tag of a POST form in the GUI's HTML (the CSRF field goes right after it).
_POST_FORM = re.compile(rb"<form\b[^>]*\bmethod=[\"']?post\b[^>]*>", re.IGNORECASE)


# Where /mcp takes personal tokens: the local mode (any sign-in), and the public mode with
# HA sign-in (ADR 126 O16).
TOKEN_MODES = {("local", m) for m in ("ha", "entra", "ingress", "none")} | {("public", "ha")}


def _not_mine(sess: Any, mine: str | None) -> str:
    """The label of the disconnect button on the pending card."""
    return "Not mine" if principal(sess.idp, sess.subject) == mine else "Disconnect"


ALL_VIEWS = Access(roles=(ADMIN,), views=KNOWN_VIEWS, known_views=KNOWN_VIEWS)


def freshness_card(label: str, part: Part | None) -> tuple[str, Any, str]:
    """A card of ADR 135 point 8: the time, or why there is none."""
    if part is None or part.status == "unknown":
        return (label, "unknown", "")
    if part.status == "not_yet":
        return (label, "not yet", "")
    cls = "bad" if part.status == "stale" else "ok"
    if part.beyond and part.last is not None:
        days = round((datetime.now(UTC) - part.last).total_seconds() / 86400)
        return (label, f"older than {days} days", cls)
    return (label, part.last.isoformat() if part.last else None, cls)


def state_change_class(last_state: str | None, parts: dict[str, Part], now: datetime) -> str:
    """Card class of the last state change (ADR 135 point 8): 15 min without a change
    warns, the threshold of point 2 is bad. Only a reading of the states part that is
    ok softens it; without one yet (first visit) it stays bad."""
    if last_state and now - datetime.fromisoformat(last_state) < timedelta(minutes=15):
        return "ok"
    if last_state and "states" in parts and parts["states"].status == "ok":
        return "warn"
    return "bad"


class AdminApp:
    # The news job of this process (set by start_news), for an admin's "check now".
    _news_job: NewsJob | None = None

    def __init__(
        self,
        settings: AdminSettings,
        *,
        data: DataAccess | None,
        audit: AuditSink | None = None,
        oidc: EntraOIDC | None = None,
        ha_login: HomeAssistantLogin | None = None,
        tokens: TokenStore | None = None,
        analysis: SettingsStore | None = None,
        access: AccessStore | None = None,
        answer_sets: AnswerSetStore | None = None,
        reader_filter: ReaderFilterStore | None = None,
        policy: Policy | None = None,
        instances: AdminInstanceStore | None = None,
        codes: BootstrapStore | None = None,
        wipe: Callable[[], dict[str, Any]] | None = None,
        lake_fp: Callable[[], frozenset[str]] | None = None,
        reset_grace: float = RESET_GRACE,
        ingress_directory: HAUserDirectory | None = None,
        news_store: Any = None,
    ) -> None:
        self.settings = settings
        self.data = data
        self.audit = audit or LogAuditSink()
        key = settings.admin_session_key
        secret = key.get_secret_value() if key else "dev-only-session-key-not-for-production"
        self.sessions = Signer(secret, "session")
        self._csrf_key = hashlib.sha256(f"csrf:{secret}".encode()).digest()
        self.transactions = Signer(secret, "login")
        self.secure = str(settings.base_url or "").startswith("https://")
        if oidc is None and settings.auth_mode == "entra":
            client_secret = settings.entra_client_secret
            oidc = EntraOIDC(
                tenant_id=settings.entra_tenant_id or "",
                client_id=settings.entra_client_id or "",
                client_secret=client_secret.get_secret_value() if client_secret else "",
                redirect_uri=settings.redirect_uri,
            )
        self.oidc = oidc
        # Home Assistant: from the environment, or entered on the setup page (ADR 077).
        self.ha = settings.ha_resolver()
        self.ha_login = ha_login  # fixed (tests); else built from the current connection
        self._ha_login_built: tuple[tuple[str, str], HomeAssistantLogin] | None = None
        dsn = settings.audit_dsn
        # Personal tokens: the local mode, and the public mode with HA sign-in (ADR 126 O16).
        if tokens is None and dsn and (settings.access_mode, settings.auth_mode) in TOKEN_MODES:
            tokens = PostgresTokenStore(dsn)
        self.tokens = tokens
        if analysis is None and dsn:
            analysis = PostgresSettingsStore(dsn)
        self.analysis = analysis
        # Users, roles and sessions of xomtra (ADR 097 B, ADR 098 N5); in memory without
        # a database (local development).
        if access is None:
            access = PostgresAccessStore(dsn) if dsn else MemoryAccessStore()
        self.access = access
        if codes is None:
            codes = PostgresBootstrapStore(dsn) if dsn else MemoryBootstrapStore()
        self.codes = codes
        self._ingress_seen: dict[str, tuple[float, str | None]] = {}
        self._directory = HAUserDirectory(self._ha_connection, cache_seconds=0)
        # Behind Ingress: who is an HA administrator, when the Supervisor does not say.
        self._ingress_directory = ingress_directory or HAUserDirectory(
            self._ha_connection, cache_seconds=INGRESS_DIRECTORY_SECONDS
        )
        if answer_sets is None and dsn:
            answer_sets = PostgresAnswerSetStore(dsn)
        self.answers = AnswersPage(answer_sets, self._audit, self._form)
        if reader_filter is None and dsn:
            reader_filter = PostgresReaderFilterStore(dsn)
        self.time_zone, self.news = (
            TimeZoneSection(settings, self._audit, self._form),
            self._news_card(news_store),
        )
        self.reader = ReaderPage(
            reader_filter,
            data,
            policy or Policy.load(settings.policy_file),
            self._audit,
            self._form,
        )
        self.ingress = settings.auth_mode == "ingress"
        # The Home Assistant instance the data belong to (ADR 096).
        if instances is None and dsn:
            instances = PostgresAdminInstanceStore(dsn)
        self._lake_fp = lake_fp or (_lake_fingerprint if data is not None else None)
        self.reset = ResetFlow(
            instances, self._audit, wipe=wipe or _wipe_lake, grace=reset_grace, addon=self.ingress
        )
        self.headers = dict(HEADERS)
        if self.ingress:
            # Home Assistant shows the GUI in an iframe of its own origin.
            self.headers["Content-Security-Policy"] = (
                "default-src 'self'; frame-ancestors 'self'; form-action 'self'"
            )
            self.headers["X-Frame-Options"] = "SAMEORIGIN"
        elif ha_login is not None:
            self._allow_form_action(ha_login.ha_auth_url)

    def _allow_form_action(self, ha_auth_url: str) -> None:
        # Sign-out posts a form whose redirects end at Home Assistant's sign-in page.
        origin = urlparse(ha_auth_url)
        self.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; form-action 'self' "
            f"{origin.scheme}://{origin.netloc}"
        )

    async def _ha_login(self) -> HomeAssistantLogin | None:
        """Sign-in through Home Assistant with the current connection (None: not yet)."""
        if self.settings.auth_mode != "ha":
            return None
        if self.ha_login is not None:
            return self._hooked(self.ha_login)
        conn = await asyncio.to_thread(self.ha.get)
        if conn is None:
            return None
        urls = (conn.url, self.settings.ha_auth_url or conn.url)
        if self._ha_login_built is None or self._ha_login_built[0] != urls:
            login = HomeAssistantLogin(
                ha_url=urls[0],
                ha_auth_url=urls[1],
                client_id=self.settings.client_id,
                redirect_uri=self.settings.redirect_uri,
            )
            self._ha_login_built = (urls, self._hooked(login))
            self._allow_form_action(urls[1])
        return self._ha_login_built[1]

    def _hooked(self, login: HomeAssistantLogin) -> HomeAssistantLogin:
        """ADR 126 D: an HA administrator's sign-in records HA's users; a sign-in whose
        HA token stayed unrevoked is audited."""
        if isinstance(login, HomeAssistantLogin):  # not a stand-in of a test
            login.on_directory = self._directory_of_sign_in if self.syncs_directory() else None
            login.on_unrevoked = self._audit_unrevoked
            login.directory_needs_mfa = self.settings.ha_require_mfa
        return login

    # ---- session -------------------------------------------------------------------

    async def user(self, request: Request) -> dict[str, Any] | None:  # noqa: PLR0911
        """The signed-in user with the role xomtra gives them now, or None.

        The cookie carries only the id of a session row (ADR 098 N5): signing out,
        *Disconnect everywhere* and a changed or removed role take effect at once.
        Raises :class:`AccessStoreError` when the database is unavailable.
        """
        if self.settings.auth_mode == "none":
            return {
                "sub": "dev",
                "name": "Developer",
                "username": "Developer",
                "roles": [ADMIN],
                "idp": None,
            }
        if self.ingress:
            return await self._ingress_user(request)
        data = self.sessions.loads(request.cookies.get(SESSION_COOKIE))
        sid = data.get("sid") if data else None
        if not isinstance(sid, str):
            return None
        row = await asyncio.to_thread(self.access.admin_session, sid)
        if row is None or not row.active():
            return None
        reset_at = self.reset.finished_at
        if reset_at is not None and row.created_at < reset_at:
            # Signed in before the data were reset to another instance: sign in again.
            return None
        who = principal(row.idp, row.subject)
        role = await asyncio.to_thread(self.access.principal_role, who) if who else None
        if role is None:
            return None
        return {
            "sub": row.subject,
            "name": row.name,
            "username": row.name,
            "roles": [role],
            "idp": row.idp,
            "sid": row.id,
            "principal": who,
        }

    async def _ingress_user(self, request: Request) -> dict[str, Any] | None:
        """The HA user that the Supervisor's Ingress proxy names (ADR 070).

        Only requests from the proxy reach this (see :class:`RequestView`), and the
        Supervisor drops these headers from the browser's request before it sets them.
        Fail-closed: xomtra.Admin only for a proven HA administrator, from the groups
        the Supervisor sends or else from HA's user directory (``config/auth/list``,
        which the Supervisor's token may read). Other users get the role an admin gave
        that HA user (ADR 097 B); without one, or with the directory unavailable and no
        role, access is refused. ``panel_admin`` only hides the sidebar entry.
        """
        headers = request.headers
        user_id = headers.get("x-remote-user-id", "").strip()
        if not user_id:
            return None
        allowed = set(self.settings.ha_allowed_users)
        if allowed and user_id not in allowed:  # by id only: names are not unique (N7)
            return None
        verdict = await self._ingress_is_admin(user_id, headers.get("x-remote-user-groups"))
        if verdict is None:  # HA no longer lists the user, or the user is deactivated
            return None
        is_admin = verdict is True
        username = headers.get("x-remote-user-name", "").strip() or user_id
        name = headers.get("x-remote-user-display-name", "").strip() or username
        listed = await self._ingress_seen_role(user_id, name, is_admin)
        role = ADMIN if is_admin else listed
        if role is None:
            return None
        return {
            "sub": user_id,
            "name": name,
            "username": username,
            "roles": [role],
            "idp": "ha-ingress",
            "principal": principal("ha-ingress", user_id),
        }

    async def _ingress_is_admin(self, user_id: str, groups: str | None) -> bool | None:
        """True for an HA administrator, False otherwise or when unknown (fail-closed),
        None when HA's directory lists the user as deactivated or not at all."""
        if groups is not None:
            return ADMIN_GROUP in {g.strip() for g in groups.split(",")}
        users = await self._ingress_directory.users()
        if users is None:
            logger.warning(
                "Home Assistant users could not be listed: Ingress users are not xomtra.Admin"
            )
            return False
        entry = users.get(user_id)
        if entry is None or not entry.is_active:
            return None
        return entry.is_admin

    async def _ingress_seen_role(self, user_id: str, name: str, is_admin: bool) -> str | None:
        """Records the Ingress user (for their tokens' role) at most every 5 minutes."""
        now = time.monotonic()
        key = f"{user_id}|{is_admin}"
        cached = self._ingress_seen.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]
        role = await asyncio.to_thread(self.access.ha_user_seen, user_id, name, is_admin)
        if len(self._ingress_seen) > 1000:
            self._ingress_seen.clear()
        self._ingress_seen[key] = (now + INGRESS_SEEN_SECONDS, role)
        return role

    def _cookie(self, resp: Response, name: str, value: str, max_age: int) -> None:
        resp.set_cookie(
            name,
            value,
            max_age=max_age,
            path=prefix(),
            secure=self.secure,
            httponly=True,
            samesite="lax",
        )

    async def _audit(
        self,
        tool: str,
        user: dict[str, Any] | None,
        *,
        decision: str = "allowed",
        outcome: str = "ok",
        error: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> None:
        record = AuditRecord(
            tool=f"admin:{tool}",
            decision=decision,  # type: ignore[arg-type]
            outcome=outcome,  # type: ignore[arg-type]
            arguments=arguments or {},
            subject=(user or {}).get("sub"),
            username=(user or {}).get("username"),
            roles=list((user or {}).get("roles", [])),
            client_id="admin-gui",
            idp=(user or {}).get("idp"),
            error=error,
        )
        await self.audit.write(record)

    def protected(
        self,
        name: str,
        handler: Handler,
        *,
        audit: bool = True,
        roles: frozenset[str] = ADMIN_ONLY,
    ) -> Callable[[Request], Awaitable[Response]]:
        """Signed-in users whose role is in ``roles`` (default: Admin only, ADR 097 B7);
        ``audit=False`` for handlers that audit themselves."""

        async def endpoint(request: Request) -> Response:  # noqa: PLR0911
            try:
                user = await self.user(request)
            except AccessStoreError:
                return HTMLResponse(
                    page("Unavailable", "<p class=bad>The database is unavailable.</p>", None),
                    503,
                    headers=self.headers,
                )
            if user is None and self.ingress:
                return self._ingress_refused()
            if user is None:
                return RedirectResponse(f"{prefix()}/login", status_code=303)
            if request.method == "POST" and not await self._post_allowed(request, user):
                logger.warning(
                    "Refused POST %s: Sec-Fetch-Site %r, Origin %r",
                    request.url.path,
                    request.headers.get("sec-fetch-site"),
                    request.headers.get("origin"),
                )
                return Response("Cross-site request refused", status_code=403)
            role = next(iter(user.get("roles") or []), None)
            if role not in roles:
                return await self._role_refused(name, request, user)
            view.current.set(
                replace(view.current.get(), admin=role == ADMIN, stale=self._stale_causes(role))
            )
            if audit:
                try:
                    await self._audit(name, user, arguments=dict(request.query_params))
                except AuditError:
                    return HTMLResponse(
                        "Audit is unavailable.", status_code=503, headers=self.headers
                    )
            resp = await handler(request, user)
            resp.headers.update(self.headers)
            if self.ingress and isinstance(resp, HTMLResponse):
                self._add_csrf(resp, self._csrf_token(request, user))
            return resp

        return endpoint

    async def _role_refused(self, name: str, request: Request, user: dict[str, Any]) -> Response:
        """A page or action the user's role may not use: refused and audited."""
        if request.method == "GET" and request.url.path.rstrip("/") == PREFIX:
            # The overview is for admins; everyone else starts at their tokens.
            return RedirectResponse(f"{prefix()}/tokens", status_code=303)
        try:
            await self._audit(
                name,
                user,
                decision="denied",
                outcome="denied",
                error="role may not use this page",
                arguments=dict(request.query_params),
            )
        except AuditError:
            logger.warning("Could not audit a refused page")
        view.current.set(replace(view.current.get(), admin=False))
        body = (
            "<p class=bad>Your role may not open this page.</p>"
            f"<p><a href='{prefix()}/tokens'>Your AI assistants</a></p>"
        )
        return HTMLResponse(
            page("Access refused", body, user.get("username")), 403, headers=self.headers
        )

    # ---- cross-site requests ---------------------------------------------------------

    def _csrf_token(self, request: Request, user: dict[str, Any]) -> str:
        """Form token of this HA user in this Ingress session (X-Ingress-Path)."""
        msg = f"{user.get('sub')}|{request.headers.get('x-ingress-path', '')}"
        return hmac.new(self._csrf_key, msg.encode(), hashlib.sha256).hexdigest()

    @staticmethod
    def _add_csrf(resp: HTMLResponse, token: str) -> None:
        field = f"<input type=hidden name=csrf value={token}>".encode()
        body = _POST_FORM.sub(lambda m: m.group(0) + field, bytes(resp.body))
        resp.body = body
        resp.headers["content-length"] = str(len(body))

    async def _post_allowed(self, request: Request, user: dict[str, Any]) -> bool:
        if not self.ingress:
            return self._same_origin(request)
        # Behind HA Ingress neither header is reliable: browsers send Sec-Fetch-* only to
        # https (and localhost) origins, and HA is mostly opened over plain http in the
        # LAN, while the Origin need not match the X-Forwarded-Host that reaches the
        # add-on. Forms carry a token of the user and the Ingress session instead.
        if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
            return False
        sent = (await self._form(request)).get("csrf", "")
        return hmac.compare_digest(sent.encode(), self._csrf_token(request, user).encode())

    def _same_origin(self, request: Request) -> bool:
        # Sec-Fetch-Site is set by the browser and cannot be set by a page. It decides
        # where present: behind proxies (Home Assistant Ingress behind a reverse proxy,
        # Nabu Casa, the companion app) the Origin need not match any forwarded host.
        fetch_site = request.headers.get("sec-fetch-site")
        if fetch_site:
            return fetch_site in {"same-origin", "none"}
        origin = request.headers.get("origin")
        if not origin:
            return True
        if self.ingress:
            # Home Assistant's own host, as its Ingress proxy passes it on
            host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
            return bool(host) and urlparse(origin).netloc == host
        expected = urlparse(str(self.settings.base_url or request.base_url))
        return urlparse(origin).netloc == expected.netloc

    def _ingress_refused(self) -> Response:
        body = (
            "<p class=bad>Home Assistant did not name a user of xomtra for this request. "
            "Open xomtra from the Home Assistant sidebar as an administrator.</p>"
        )
        return HTMLResponse(page("Access refused", body, None), 403, headers=self.headers)

    # ---- auth routes ---------------------------------------------------------------

    async def login(self, request: Request) -> Response:  # noqa: PLR0911
        if self.ingress:
            return RedirectResponse(f"{prefix()}/", status_code=303)
        query = request.query_params
        if (
            request.cookies.get(SIGNED_OUT_COOKIE)
            and query.get("start") != "1"
            and not bootstrap.plausible(query.get("bootstrap", "")[:64])
        ):
            return RedirectResponse(f"{prefix()}{SIGNED_OUT_PATH}", status_code=303)
        ha_login = await self._ha_login()
        if ha_login is None and self.settings.auth_mode == "ha":
            if self.ha.storable:
                return RedirectResponse(f"{prefix()}{setup.PATH}", status_code=303)
            return self._login_failed("Home Assistant is not configured.", 503)
        if ha_login is not None:
            tx = LoginTransaction.new()
            resp = RedirectResponse(ha_login.authorize_url(tx.state), status_code=303)
            self._cookie(resp, TX_COOKIE, self.transactions.dumps({"state": tx.state}, 600), 600)
            return resp
        if self.oidc is None:
            return RedirectResponse(f"{prefix()}/", status_code=303)
        tx = LoginTransaction.new()
        choose = request.query_params.get("account") == "choose"
        resp = RedirectResponse(self.oidc.authorize_url(tx, choose=choose), status_code=303)
        data = {"state": tx.state, "nonce": tx.nonce, "verifier": tx.verifier}
        code = request.query_params.get("bootstrap", "")[:64]
        if code and bootstrap.plausible(code):
            # The one-time code that makes this sign-in an admin (ADR 097 B3).
            data["bootstrap"] = code
        value = self.transactions.dumps(data, 600)
        self._cookie(resp, TX_COOKIE, value, 600)
        return resp

    async def callback(self, request: Request) -> Response:
        ha_login = await self._ha_login()
        if self.ingress or (self.oidc is None and ha_login is None):
            return RedirectResponse(f"{prefix()}/", status_code=303)
        tx_data = self.transactions.loads(request.cookies.get(TX_COOKIE))
        state, code = request.query_params.get("state"), request.query_params.get("code")
        if tx_data is None or not state or state != tx_data.get("state") or not code:
            return self._login_failed("The sign-in expired or was not started here.")
        if ha_login is not None or self.oidc is None:
            return await self._ha_callback(code)
        tx = LoginTransaction(tx_data["state"], tx_data["nonce"], tx_data["verifier"])
        try:
            claims = await self.oidc.exchange(code, tx)
        except LoginError as err:
            return self._login_failed(str(err))
        return await self._entra_signed_in(claims, str(tx_data.get("bootstrap") or ""))

    async def _entra_signed_in(self, claims: dict[str, Any], code: str) -> Response:
        """The role is xomtra's own (ADR 097 B1); Entra only says who the user is, its app
        roles give no role (ADR 126 A2). A valid one-time code makes the user an admin
        (ADR 097 B3)."""
        tid, oid = claims.get("tid"), claims.get("oid")
        if not isinstance(tid, str) or not isinstance(oid, str) or not tid or not oid:
            return self._login_failed("Entra ID sent no tenant or object id.")
        subject = f"{tid}:{oid}"
        who = f"entra:{subject}"
        user: dict[str, Any] = {
            "sub": subject,
            "name": claims.get("name"),
            "username": claims.get("preferred_username") or claims.get("email"),
            "roles": [],
            "idp": "entra",
            "principal": who,
        }
        try:
            role = await asyncio.to_thread(
                self.access.entra_user_seen, who, user["name"], user["username"], None
            )
            used = bool(code) and await asyncio.to_thread(
                self.codes.use, code, bootstrap.ADMIN, user["username"] or who
            )
            if used:
                await asyncio.to_thread(
                    self.access.set_entra_user_role, who, ADMIN, "one-time code", SETUP_CODE
                )
                role = ADMIN
                await self._audit("bootstrap", dict(user, roles=[ADMIN]))
        except (AccessStoreError, BootstrapError):
            return self._login_failed("The database is unavailable.", 503)
        if role is None:
            await self._audit(
                "login", user, decision="denied", outcome="denied", error="no role in xomtra"
            )
            return self._login_failed(
                "Your account has no access to xomtra yet: an admin of xomtra gives it on "
                "the page Users.",
                status_code=403,
            )
        return await self._start_session(dict(user, roles=[role]))

    async def _ha_callback(self, code: str) -> Response:
        ha_login = await self._ha_login()
        if ha_login is None:
            return self._login_failed("Sign-in is not configured.")
        try:
            ha_user = await ha_login.exchange(code)
        except HALoginError as err:
            return self._login_failed(str(err))
        s = self.settings
        try:
            # Recorded like a sign-in of the Claude connector: the admin sees who waits.
            listed = await asyncio.to_thread(
                self.access.ha_user_seen, ha_user.id, ha_user.name, ha_user.admin
            )
        except AccessStoreError:
            return self._login_failed("The database is unavailable.", 503)
        roles = roles_for(ha_user, RoleMap.parse(s.ha_role_map), s.ha_allowed_users, listed)
        user: dict[str, Any] = {
            "sub": ha_user.id,
            "name": ha_user.name,
            "username": ha_user.name,
            "roles": roles,
            "idp": "ha",
            "principal": principal("ha", ha_user.id),
        }
        if not roles:
            await self._audit(
                "login", user, decision="denied", outcome="denied", error="no role in xomtra"
            )
            return self._login_failed(
                "Your Home Assistant account has no access to xomtra yet: an administrator "
                "gives it on the page Users.",
                status_code=403,
            )
        if s.ha_require_mfa and not ha_user.mfa:
            # ADR 115: the same rule as for the Claude connector (XOMTRA_HA_REQUIRE_MFA).
            await self._audit(
                "login",
                user,
                decision="denied",
                outcome="denied",
                error="no two-factor authentication",
            )
            return self._login_failed(
                "Your Home Assistant account has no two-factor authentication. "
                + NO_TWO_FACTOR_HINT,
                status_code=403,
            )
        return await self._start_session(user)

    async def start_session(self, user: dict[str, Any]) -> str:
        """A session row of the admin GUI (ADR 098 N5); returns the cookie value."""
        hours = self.settings.admin_session_hours
        sid = f"adm_{secrets.token_urlsafe(24)}"
        await asyncio.to_thread(
            self.access.admin_session_start,
            sid,
            str(user.get("idp")),
            str(user.get("sub")),
            # the sign-in name, as before (audit, X-Xomtra-User for the Dagster UI)
            user.get("username") or user.get("name"),
            hours,
        )
        return self.sessions.dumps({"sid": sid}, hours * 3600)

    async def _start_session(self, user: dict[str, Any]) -> Response:
        try:
            cookie = await self.start_session(user)
        except AccessStoreError:
            return self._login_failed("The database is unavailable.", 503)
        await self._audit("login", user)
        hours = self.settings.admin_session_hours
        start = "/" if ADMIN in (user.get("roles") or []) else "/tokens"
        resp = RedirectResponse(f"{prefix()}{start}", status_code=303)
        self._cookie(resp, SESSION_COOKIE, cookie, hours * 3600)
        resp.delete_cookie(TX_COOKIE, path=prefix())
        self._delete_cookie(resp, SIGNED_OUT_COOKIE)
        return resp

    def _delete_cookie(self, resp: Response, name: str) -> None:
        resp.delete_cookie(name, path=prefix(), secure=self.secure, httponly=True, samesite="lax")

    def _login_failed(self, message: str, status_code: int = 400) -> Response:
        body = f"<p class=bad>{e(message)}</p><p><a href='{prefix()}/login'>Sign in again</a></p>"
        return HTMLResponse(page("Sign-in failed", body, None), status_code, headers=self.headers)

    async def logout(self, request: Request) -> Response:
        if self.ingress:
            # Nothing to sign out of behind Ingress (Home Assistant holds the session).
            return RedirectResponse(f"{prefix()}/", status_code=303)
        if not self._same_origin(request):
            return Response("Cross-site request refused", status_code=403)
        data = self.sessions.loads(request.cookies.get(SESSION_COOKIE))
        sid = data.get("sid") if data else None
        try:
            user = await self.user(request)
            if isinstance(sid, str):
                await asyncio.to_thread(self.access.revoke_session, sid, "signed out")
        except AccessStoreError:
            # Fail-closed: the session row would stay valid, so say so and keep the
            # cookie instead of showing "Signed out" for a session that still works.
            return HTMLResponse(
                page(
                    "Sign-out failed",
                    "<p class=bad>The database is unavailable: you are still signed in. "
                    "Try to sign out again later.</p>",
                    None,
                ),
                503,
                headers=self.headers,
            )
        if user is not None:
            await self._audit("logout", user)
        # Not to /login: that goes straight on to the identity provider, and Entra ID
        # (or Home Assistant with trusted networks) signs the browser in again at once
        # with its own session, so the user seemed never to sign out.
        resp = RedirectResponse(f"{prefix()}{SIGNED_OUT_PATH}", status_code=303)
        self._delete_cookie(resp, SESSION_COOKIE)
        self._cookie(resp, SIGNED_OUT_COOKIE, "1", SIGNED_OUT_SECONDS)
        return resp

    async def signed_out(self, request: Request) -> Response:
        """The page after signing out; it starts no sign-in by itself."""
        again = f"{prefix()}/login?start=1"
        if self.oidc is not None and self.settings.auth_mode != "ha":
            # Entra ID would pick the same account again without asking.
            again += "&amp;account=choose"
        body = f'<p>You are signed out of xomtra.</p><p><a href="{again}">Sign in again</a></p>'
        return HTMLResponse(page("Signed out", body, None), headers=self.headers)

    async def check(self, request: Request) -> Response:
        """Caddy forward_auth for the Dagster UI: 200 for admins, else to sign-in."""
        try:
            user = await self.user(request)
        except AccessStoreError:
            return Response("Unavailable", status_code=503)
        if user is None or ADMIN not in (user.get("roles") or []):
            return RedirectResponse(f"{prefix()}/login", status_code=302)
        return Response(status_code=200, headers={"X-xomtra-User": str(user.get("username"))})

    # ---- pages ---------------------------------------------------------------------

    def _no_data(self, user: dict[str, Any], title: str) -> Response:
        body = "<p class=warn>The lake is not configured for the admin GUI.</p>"
        return HTMLResponse(page(title, body, user.get("username")))

    async def overview(
        self, request: Request, user: dict[str, Any], *, note: str = "", status_code: int = 200
    ) -> Response:
        """Is it running and what did xomtra find: the cards, then the findings."""
        conn = await asyncio.to_thread(self.ha.get)
        ha = await status.ha_status(conn.url if conn else None, conn.token if conn else None)
        lake: dict[str, Any] = {}
        if self.data is not None:
            lake = await asyncio.to_thread(status.lake_overview, self.data)
        now = datetime.now(UTC)
        parts: dict[str, Part] = {}
        if self.freshness is not None:
            # ADR 135 point 4: pages read only the cache; the first visit starts a read.
            parts = self.freshness.peek(ALL_VIEWS) or {}
        last_state = lake.get("last_state")
        fresh_cls = state_change_class(last_state, parts, now)
        if not ha.get("configured"):
            ha_card = ("Home Assistant", "not configured", "warn")
        elif ha.get("ok"):
            ha_card = ("Home Assistant", ha_host(conn.url if conn else None), "ok")
        else:
            ha_card = (
                "Home Assistant",
                "refused" if ha.get("data_admin") else "unreachable",
                "bad",
            )
        disk = self._disk()
        body = cards(
            [
                ha_card,
                *([disk[0]] if disk else []),
                ("Data lake size", lake_size(lake.get("lake_bytes")), ""),
                *(
                    [
                        ("Held by old snapshots", lake_size(lake.get("old_snapshot_bytes")), ""),
                        ("Files awaiting deletion", lake.get("files_awaiting_deletion"), ""),
                    ]
                    if lake.get("files_awaiting_deletion") is not None
                    else []
                ),
                ("Last data state change", last_state, fresh_cls),
                freshness_card("Last processed state change", parts.get("states")),
                ("Last hourly statistic", lake.get("last_statistic"), ""),
                freshness_card("Last processed hourly statistic", parts.get("statistics")),
                freshness_card("Last analysis", parts.get("analysis")),
                freshness_card("Catalog profiled", parts.get("catalog")),
            ]
        )
        if ha.get("error"):
            body += connection_error(ha)
        body += data_account_help(ha)
        body += await self._directory_age_warning()
        body = self._instance_banner(await self.reset.state()) + body
        if disk and disk[1]:
            body += disk[1]
        limits = await self._run_limits()
        if limits is not None and limits.over_safe_limit:
            body += over_safe_html(limits.estimate_mib, limits.ram_mib)
        body = note + body + await self._drops() + await self._findings(request, limits)
        body += await self.news.html()
        body += (
            f"<p class=muted><a href='{prefix()}/diagnostics'>Download diagnostics</a> "
            "for a support request: versions, settings and status, without secrets, "
            "addresses or entities. It is not sent anywhere; check it before you share "
            "it.</p>"
        )
        return HTMLResponse(page("Overview", body, user.get("username")), status_code)

    @functools.cached_property
    def freshness(self) -> Freshness | None:
        """How current the data are (ADR 135); the admin role sees every view."""
        return Freshness(self.data) if self.data is not None else None

    def _stale_causes(self, role: str | None) -> tuple[str, ...]:
        """Causes for the banner, from the cache only: a page never waits for the lake."""
        if role != ADMIN or self.freshness is None:
            return ()
        parts = self.freshness.peek(ALL_VIEWS) or {}
        stale = {n for n, p in parts.items() if p.status == "stale"}
        causes = []
        if stale & {"states", "statistics"}:
            causes.append("processing")
        if stale & {"analysis", "catalog", "weekly"}:
            causes.append("analysis")
        return tuple(causes)

    async def download_diagnostics(self, _: Request, user: dict[str, Any]) -> Response:
        """The diagnostic bundle as a download (ADR 114); the gate audits the view."""
        bundle = await diagnostics.collect(self)
        name = diagnostics.filename(bundle)
        return Response(
            json.dumps(bundle, ensure_ascii=False, indent=2, default=str),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    async def ha_page(self, request: Request, user: dict[str, Any]) -> Response:
        """Home Assistant > Connection: state of the connection and where it is set."""
        conn = await asyncio.to_thread(self.ha.get)
        ha = await status.ha_status(conn.url if conn else None, conn.token if conn else None)
        if not ha.get("configured"):
            state = ("Home Assistant", "not configured", "warn")
        elif ha.get("ok"):
            state = ("Home Assistant", "reachable", "ok")
        else:
            state = ("Home Assistant", "refused" if ha.get("data_admin") else "unreachable", "bad")
        body = cards(
            [
                state,
                ("Address", ha_host(conn.url if conn else None) if conn else None, ""),
                ("Entities in HA", ha.get("entities"), ""),
            ]
        )
        if ha.get("error"):
            body += connection_error(ha)
        body += data_account_help(ha)
        if self.ingress:
            body += (
                "<p class=muted>The add-on reaches this Home Assistant through the "
                "Supervisor; there is no URL or token to set.</p>"
            )
        elif self.ha.from_env:
            body += (
                "<p class=muted>The Home Assistant connection is set in the environment "
                "(<code>XOMTRA_HA_URL</code>, <code>XOMTRA_HA_TOKEN</code> in .env). Change "
                "it there and restart xomtra.</p>"
            )
        elif self.ha.storable:
            body += (
                f"<p><a class=button href='{prefix()}{setup.PATH}'>Change the Home Assistant "
                "URL or token</a></p>"
            )
        return HTMLResponse(page("Home Assistant connection", body, user.get("username")))

    def _disk(self) -> tuple[tuple[str, Any, str], str] | None:
        """Card and note on the free space of the lake's disk (ADR 072)."""
        worker = self.settings.lake_data_path  # the worker pauses / prunes on this disk
        path = worker or self.settings.disk_path
        if not path:
            return None
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            return ("Free disk", "unknown", "warn"), ""
        ratio = usage.free / usage.total if usage.total else 1.0
        value = f"{usage.free / 2**30:,.1f} GiB · {ratio:.0%}"
        stop, low = self.settings.worker_stop_free_ratio, self.settings.worker_min_free_ratio
        if not worker:
            cls = "bad" if ratio < stop else "warn" if ratio < low else "ok"
            note = (
                "<p class=warn>Little free space on the disk with the data. Free some space "
                "or shorten the retention, before Postgres and SeaweedFS stop writing.</p>"
                if cls != "ok"
                else ""
            )
            return ("Free disk", value, cls), note
        if ratio < stop:
            note = (
                f"<p class=bad>Less than {stop:.0%} free on the disk: collecting is paused "
                "and only the retention runs. Free some space or shorten the retention; "
                "xomtra then resumes and catches up from Home Assistant's history.</p>"
            )
            return ("Free disk", value, "bad"), note
        if ratio < low:
            note = (
                f"<p class=warn>Less than {low:.0%} free on the disk: the retention runs "
                f"early. Below {stop:.0%} collecting pauses.</p>"
            )
            return ("Free disk", value, "warn"), note
        return ("Free disk", value, "ok"), ""

    async def catalog(self, request: Request, user: dict[str, Any]) -> Response:
        data = self.data
        if data is None:
            return self._no_data(user, "Catalog")
        q = request.query_params.get("q", "")[:200]
        kind = request.query_params.get("kind", "")
        kind = kind if kind in KINDS else ""
        stale = request.query_params.get("stale") == "1"
        rows = await asyncio.to_thread(status.catalog_rows, data, q, kind, stale)
        options = "".join(
            f"<option value='{k}'{' selected' if k == kind else ''}>{k or 'all kinds'}</option>"
            for k in ("", *KINDS)
        )
        form = (
            "<form class=filters method=get>"
            f"<input name=q value='{e(q)}' placeholder='search'>"
            f"<select name=kind>{options}</select>"
            f"<label><input type=checkbox name=stale value=1{' checked' if stale else ''}> "
            "stale only</label><button>Filter</button></form>"
        )
        kinds = await asyncio.to_thread(status.catalog_kinds, data)
        summary = (
            f"<p class=muted>Profiled at {fmt(kinds[0]['profiled_at'])}</p>"
            + table(
                ["entity kind", "entities", "stale entities"],
                [(k["kind"], k["entities"], k["stale"]) for k in kinds],
                {1, 2},
            )
            + "<h2>Entities</h2>"
            if kinds
            else ""
        )
        cols = list(rows[0]) if rows else ["entity_id"]
        numeric = {
            i
            for i, c in enumerate(cols)
            if c.startswith(("value_", "changes", "numeric", "missing"))
        }
        body = summary + form + f"<p class=muted>{len(rows)} entities (max 500)</p>"
        if not rows and not await asyncio.to_thread(status.catalog_profiled, data):
            # A new installation: the daily profile fills the catalog, not the ingest,
            # so explain the empty page instead of showing an empty table.
            zone = await asyncio.to_thread(self.settings.time_zone)
            body += (
                "<p class=muted>No profile yet. The catalog is profiled once a day at "
                "04:15; a new installation shows its entities after the first night.</p>"
                f"<p class=muted>Time zone: <bdi>{e(zone.name)}</bdi> "
                f"(source: {e(zone.source)})</p>"
            )
            return HTMLResponse(page("Catalog", body, user.get("username")))
        body += table(cols, [list(r.values()) for r in rows], numeric)
        return HTMLResponse(page("Catalog", body, user.get("username")))

    async def drift(self, request: Request, user: dict[str, Any]) -> Response:
        data = self.data
        if data is None:
            return self._no_data(user, "Entity changes")
        rows = await asyncio.to_thread(status.drift_rows, data)
        week = await asyncio.to_thread(status.drift_counts, data)
        cols = ["detected_at", "entity_id", "drift_type", "field", "old_value", "new_value"]
        body = (
            "<h2>Entity changes, last 7 days</h2>"
            + (
                table(["type", "count"], [(d["drift_type"], d["n"]) for d in week], {1})
                if week
                else "<p class=muted>None.</p>"
            )
            + "<h2>Last 30 days</h2>"
            + table(cols, [[r[c] for c in cols] for r in rows])
        )
        return HTMLResponse(page("Entity changes", body, user.get("username")))

    def _configured_retention(self) -> dict[str, int]:
        """Retention days of the installation (environment, the add-on's options)."""
        return {spec.key: int(getattr(self.settings, spec.key)) for spec in RETENTION_SPECS}

    async def _stored_retention(self) -> tuple[dict[str, Change], list[Change]] | None:
        """Retention periods stored in the admin GUI and their history (ADR 094);
        None without a settings store."""
        if self.analysis is None:
            return None
        current = await asyncio.to_thread(self.analysis.current)
        history = await asyncio.to_thread(self.analysis.history, 500)
        return (
            {k: c for k, c in current.items() if k in RETENTION_BY_KEY},
            [c for c in history if c.key in RETENTION_BY_KEY][:50],
        )

    def _retention_row(
        self, spec: Spec, configured: int, stored: Change | None, effective: int, now: datetime
    ) -> list[Any]:
        buttons = "<button name=action value=save>Save</button>"
        if stored is not None:
            buttons += " <button name=action value=reset>Reset</button>"
        form = (
            f"<form class=filters method=post action='{prefix()}/retention'>"
            f"<input type=hidden name=key value='{e(spec.key)}'>"
            f"<input name=value type=number inputmode=numeric min={spec.lo:g} max={spec.hi:g} "
            f"step=1 required value='{effective}' aria-label='days'>"
            "<input name=reason size=18 maxlength=200 placeholder='reason (optional)'>"
            f"{buttons}</form>"
        )
        who = f"{e(stored.changed_by)}, {fmt(stored.changed_at)}" if stored else ""
        return [
            spec.label,
            configured,
            stored.value if stored else None,
            effective,
            (now - timedelta(days=effective)).date(),
            who,
            form,
        ]

    async def retention(
        self, request: Request, user: dict[str, Any], *, note: str = "", status_code: int = 200
    ) -> Response:
        title = "Retention"
        now = datetime.now(UTC)
        configured = self._configured_retention()
        try:
            stored_all = await self._stored_retention()
        except SettingsStoreError:
            stored_all = None
            note += "<p class=bad>The settings store is unavailable.</p>"
            status_code = max(status_code, 503)
        stored, history = stored_all or ({}, [])
        body = note + (
            "<p><strong>These are the retention periods of the xomtra Data Lake, not of "
            "Home Assistant.</strong></p>"
            "<p class=muted>Applied daily at 03:30; the data files disappear about 8 days later. "
            "A value saved here wins over the installation's configuration and is used by "
            "the next run, without a restart. Reset hands the period back to the "
            "installation's configuration.</p>"
        )
        if self.analysis is None:
            body += (
                "<p class=warn>The settings store is not configured for the admin GUI; the "
                "periods cannot be changed here.</p>"
            )
            rows = [
                [
                    spec.label,
                    configured[spec.key],
                    configured[spec.key],
                    (now - timedelta(days=configured[spec.key])).date(),
                ]
                for spec in RETENTION_SPECS
            ]
            body += table(["data", "configured", "days", "deleted before"], rows, {1, 2})
        else:
            rows = []
            for spec in RETENTION_SPECS:
                change = stored.get(spec.key)
                effective = int(change.value) if change else configured[spec.key]  # type: ignore[arg-type]
                rows.append(self._retention_row(spec, configured[spec.key], change, effective, now))
            body += table(
                ["data", "configured", "stored", "days", "deleted before", "changed", ""],
                rows,
                {1, 2, 3},
                trusted_html={5, 6},
            )
            body += "<p class=muted>Allowed: 1 to 3650 days.</p>"
        window = e(self.settings.catalog_window_days)
        body += f"<p class=muted>Catalog profile window: {window} days.</p>"
        if history:
            body += "<h2>History</h2>" + table(
                ["when", "data", "value", "by", "reason"],
                [
                    [
                        c.changed_at,
                        RETENTION_BY_KEY[c.key].label,
                        "back to configuration" if c.value is None else c.value,
                        c.changed_by,
                        c.reason,
                    ]
                    for c in history
                ],
            )
        # Both editions: the section Data Lake starts with what backups cover.
        body += "<h2>Data Lake</h2>" + (BACKUP_NOTE if self.ingress else STANDARD_BACKUP_NOTE)
        if self.data is not None:
            sizes = await asyncio.to_thread(status.table_sizes, self.data)
            body += "<h2>Tables in the lake</h2>" + table(
                ["schema", "table", "rows (est.)", "files", "MiB", "delete files"],
                [list(r.values()) for r in sizes],
                {2, 3, 4, 5},
            )
        return HTMLResponse(page(title, body, user.get("username")), status_code)

    async def retention_post(self, request: Request, user: dict[str, Any]) -> Response:
        """Store a retention period (ADR 094); shortening needs a confirmation."""
        form = await self._form(request)
        spec = RETENTION_BY_KEY.get(form.get("key", ""))
        action = form.get("action", "save")
        reason = form.get("reason", "")[:200] or None
        if spec is None or action not in ("save", "reset") or self.analysis is None:
            return await self.retention(
                request, user, note="<p class=bad>Unknown setting.</p>", status_code=400
            )
        configured = self._configured_retention()[spec.key]
        value: int | None = None
        try:
            current = await asyncio.to_thread(self.analysis.current)
            change = current.get(spec.key)
            effective = int(change.value) if change else configured  # type: ignore[arg-type]
            if action == "save":
                try:
                    value = int(spec.parse(form.get("value", "")))
                except ValueError:
                    return await self.retention(
                        request,
                        user,
                        note=(
                            f"<p class=bad><b>{e(spec.label)}</b> "
                            "Enter a whole number of days from 1 to 3650.</p>"
                        ),
                        status_code=400,
                    )
            new = configured if value is None else value
            if new < effective and form.get("confirm") != "1":
                cutoff = (datetime.now(UTC) - timedelta(days=new)).date()
                keep = (
                    f"<input type=hidden name=key value='{e(spec.key)}'>"
                    f"<input type=hidden name=action value='{e(action)}'>"
                    f"<input type=hidden name=value value='{e(new)}'>"
                    f"<input type=hidden name=reason value='{e(reason or '')}'>"
                )
                note = (
                    f"<h2>{e(spec.label)}</h2>"
                    + cards(
                        [
                            ("current days", effective, ""),
                            ("new days", new, "warn"),
                            ("deleted before", cutoff, "bad"),
                        ]
                    )
                    + "<p class=warn>Shortening the period deletes the older data at the next "
                    "run. It cannot be undone; xomtra can only load again what Home Assistant "
                    "still keeps in its own history.</p>"
                    f"<form class=filters method=post action='{prefix()}/retention'>{keep}"
                    "<label><input type=checkbox name=confirm value=1 required> "
                    "delete the older data</label>"
                    "<button class=danger>Shorten</button></form>"
                )
                return await self.retention(request, user, note=note, status_code=409)
            await asyncio.to_thread(
                self.analysis.set, spec.key, value, by=user.get("username"), reason=reason
            )
            await self._audit(
                "retention_setting",
                user,
                arguments={
                    "key": spec.key,
                    "value": value,
                    "previous": effective,
                    "reason": reason,
                },
            )
        except (SettingsStoreError, AuditError):
            return await self.retention(
                request,
                user,
                note="<p class=bad>Not saved: the settings store or audit is unavailable.</p>",
                status_code=503,
            )
        return RedirectResponse(f"{prefix()}/retention", status_code=303)

    async def audit_page(self, request: Request, user: dict[str, Any]) -> Response:
        rows = await self.recent_audit()
        cols = [
            "ts",
            "username",
            "idp",
            "tool",
            "decision",
            "outcome",
            "row_count",
            "duration_ms",
            "arguments",
            "error",
        ]
        body = "<p class=muted>Last 200 calls (MCP tools and this admin)</p>"
        if rows is None:
            body += "<p class=warn>The audit database is not configured for the admin GUI.</p>"
        else:
            body += table(cols, [[r.get(c) for c in cols] for r in rows], {6, 7})
        return HTMLResponse(page("Audit log", body, user.get("username")))

    async def recent_audit(self) -> list[dict[str, Any]] | None:
        dsn = self.settings.audit_dsn
        if not dsn:
            return None

        def query() -> list[dict[str, Any]]:
            import psycopg2  # noqa: PLC0415

            with psycopg2.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT ts, username, idp, tool, decision, outcome, row_count, duration_ms, "
                    "arguments, error FROM audit.tool_call ORDER BY id DESC LIMIT 200"
                )
                cols = [d[0] for d in cur.description or []]
                out = []
                for r in cur.fetchall():
                    row = dict(zip(cols, r, strict=True))
                    row["arguments"] = json.dumps(row["arguments"], ensure_ascii=False)[:300]
                    out.append(row)
                return out

        return await asyncio.to_thread(query)

    # ---- analysis settings (ADR 060) -----------------------------------------------

    @staticmethod
    def _shown(spec: Spec, value: Value | None) -> str:
        if value is None:
            return ""
        if spec.kind == "bool":
            return "on" if value else "off"
        return f"{value:g}" if isinstance(value, float) else str(value)

    def _setting_row(self, spec: Spec, stored: Change | None) -> list[Any]:
        value = self._shown(spec, stored.value if stored else None)
        if spec.kind in ("bool", "choice"):
            options = ("on", "off") if spec.kind == "bool" else spec.choices
            current = value or self._shown(spec, spec.default)
            field = (
                "<select name=value>"
                + "".join(
                    f"<option{' selected' if o == current else ''}>{e(o)}</option>" for o in options
                )
                + "</select>"
            )
        else:
            field = (
                f"<input name=value size=8 value='{e(value)}' "
                f"placeholder='{e(self._shown(spec, spec.default))}'>"
            )
        buttons = "<button name=action value=save>Save</button>"
        if stored is not None:
            buttons += " <button name=action value=reset>Reset</button>"
        form = (
            f"<form class=filters method=post action='{prefix()}/analysis'>"
            f"<input type=hidden name=key value='{e(spec.key)}'>{field}"
            "<input name=reason size=18 maxlength=200 placeholder='reason (optional)'>"
            f"{buttons}</form>"
        )
        label = f"{e(spec.label)}<br><code>{e(spec.env)}</code>"
        if spec.help:
            label += f"<br><span class=muted>{e(spec.help)}</span>"
        who = f"{e(stored.changed_by)}, {fmt(stored.changed_at)}" if stored else ""
        return [label, self._shown(spec, spec.default), spec.bounds(), value or None, who, form]

    async def analysis_page(
        self, request: Request, user: dict[str, Any], *, note: str = "", status_code: int = 200
    ) -> Response:
        title = "Analysis parameters"
        if self.analysis is None:
            body = "<p class=warn>The audit database is not configured for the admin GUI.</p>"
            return HTMLResponse(page(title, body, user.get("username")))
        try:
            current = await asyncio.to_thread(self.analysis.current)
            history = await asyncio.to_thread(self.analysis.history, 500)
        except SettingsStoreError:
            body = "<p class=bad>The settings store is unavailable.</p>"
            return HTMLResponse(page(title, body, user.get("username")), 503)
        history = [c for c in history if c.key not in RETENTION_BY_KEY][:50]
        body = note + (
            "<p class=warn>If the findings work for you, leave these settings as they are."
            "</p>"
            "<p class=muted>A stored value wins over the ingest's environment variable, which "
            "wins over the default. The next analysis run (daily) uses it, without a "
            "restart. The statistical thresholds of the methods (false discovery rates, "
            "z thresholds, windows of the baseline) are fixed and calibrated, so they are "
            "not set here (ADR 113).</p>"
        )
        stored_window = current.get("analysis_window")
        if stored_window is not None and self.data is not None:
            limits = await self._run_limits()
            over, estimate = fixed_window_over_safe(limits, stored_window.value)
            if over and limits is not None:
                body += over_safe_html(estimate, limits.ram_mib)
        body += await self.time_zone.html()
        if any(k in BY_KEY for k in current):
            body += (
                f"<form class=filters method=post action='{prefix()}/analysis'>"
                "<input type=hidden name=action value=reset_all>"
                "<label><input type=checkbox name=confirm value=1 required> "
                "set every changed setting back to its default</label>"
                "<input name=reason size=18 maxlength=200 placeholder='reason (optional)'>"
                "<button class=danger>Reset all to defaults</button></form>"
            )
        for group in dict.fromkeys(s.group for s in SPECS):
            rows = [self._setting_row(s, current.get(s.key)) for s in SPECS if s.group == group]
            body += f"<h2>{e(group)}</h2>" + table(
                ["setting", "default", "allowed", "stored", "changed", ""],
                rows,
                trusted_html={0, 5},
            )
        body += "<h2>History</h2>" + table(
            ["when", "setting", "value", "by", "reason"],
            [
                [
                    c.changed_at,
                    c.key,
                    "back to default"
                    if c.value is None
                    else self._shown(BY_KEY[c.key], c.value)
                    if c.key in BY_KEY
                    else f"{c.value} (no longer applied, ADR 113)"
                    if c.key in REMOVED_KEYS
                    else c.value,
                    c.changed_by,
                    c.reason,
                ]
                for c in history
            ],
        )
        return HTMLResponse(page(title, body, user.get("username")), status_code)

    async def analysis_post(self, request: Request, user: dict[str, Any]) -> Response:
        form = await self._form(request)
        spec = BY_KEY.get(form.get("key", ""))
        action = form.get("action", "save")
        reason = form.get("reason", "")[:200] or None
        if action == "reset_all" and self.analysis is not None:
            return await self._reset_all(request, user, form.get("confirm") == "1", reason)
        if spec is None or action not in ("save", "reset") or self.analysis is None:
            return await self.analysis_page(
                request, user, note="<p class=bad>Unknown setting.</p>", status_code=400
            )
        value: Value | None = None
        if action != "reset":
            try:
                value = spec.parse(form.get("value", ""))
            except ValueError as err:
                return await self.analysis_page(
                    request, user, note=f"<p class=bad>{e(err)}</p>", status_code=400
                )
        try:
            await asyncio.to_thread(
                self.analysis.set, spec.key, value, by=user.get("username"), reason=reason
            )
            await self._audit(
                "analysis_setting",
                user,
                arguments={"key": spec.key, "value": value, "reason": reason},
            )
        except (SettingsStoreError, AuditError):
            return await self.analysis_page(
                request,
                user,
                note="<p class=bad>Not saved: the settings store or audit is unavailable.</p>",
                status_code=503,
            )
        return RedirectResponse(f"{prefix()}/analysis", status_code=303)

    async def news_post(self, request: Request, user: dict[str, Any]) -> Response:
        return await self.news.post(request, user, self.overview)

    async def news_check_post(self, request: Request, user: dict[str, Any]) -> Response:
        job = self._news_job
        return await self.news.check_now(
            request, user, self.overview, job.check_now if job is not None else None
        )

    async def time_zone_post(self, request: Request, user: dict[str, Any]) -> Response:
        return await self.time_zone.post(request, user, self.analysis_page)

    async def _reset_all(
        self, request: Request, user: dict[str, Any], confirmed: bool, reason: str | None
    ) -> Response:
        """Every stored analysis setting back to its default (one history row each)."""
        assert self.analysis is not None  # noqa: S101 - checked by the caller
        if not confirmed:
            return await self.analysis_page(
                request, user, note="<p class=bad>Tick the box to confirm.</p>", status_code=400
            )
        try:
            stored = await asyncio.to_thread(self.analysis.current)
            keys = sorted(k for k, c in stored.items() if k in BY_KEY and c.value is not None)
            for key in keys:
                await asyncio.to_thread(
                    self.analysis.set, key, None, by=user.get("username"), reason=reason
                )
            await self._audit(
                "analysis_setting_reset_all", user, arguments={"keys": keys, "reason": reason}
            )
        except (SettingsStoreError, AuditError):
            return await self.analysis_page(
                request,
                user,
                note="<p class=bad>Not reset: the settings store or audit is unavailable.</p>",
                status_code=503,
            )
        return RedirectResponse(f"{prefix()}/analysis", status_code=303)

    # ---- dismissed findings (ADR 060 point 6) ---------------------------------------

    async def findings_page(self, request: Request, user: dict[str, Any]) -> Response:
        """The findings moved to the overview (HLD kap. 12); old links keep working. The
        route checks the role first, so another role gets 403, not where it leads."""
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"{prefix()}/{query}", status_code=301)

    async def _findings(self, request: Request, limits: Limits | None = None) -> str:
        """Current findings with the filter and the dismissal, for the overview, with
        the limits of the analysis (ADR 078 point 7) next to the low-power indicator."""
        title = "<h2>Current findings</h2>"
        if self.analysis is None:
            return (
                title + "<p class=warn>The audit database is not configured for the admin GUI.</p>"
            )
        ftype = request.query_params.get("type", "")
        ftype = ftype if ftype in FINDING_TYPES else ""
        flagged = request.query_params.get("flagged") == "1"
        try:
            dismissed = await asyncio.to_thread(self.analysis.dismissals, 200)
        except SettingsStoreError:
            return title + "<p class=bad>The settings store is unavailable.</p>"
        rows = (
            await asyncio.to_thread(current_findings, self.data, ftype, flagged)
            if self.data is not None
            else []
        )
        options = "".join(
            f"<option value='{t}'{' selected' if t == ftype else ''}>{t or 'all types'}</option>"
            for t in ("", *FINDING_TYPES)
        )
        body = title + (
            "<p class=muted>A dismissed finding is hidden from the next analysis run on, in "
            "every window, until you undo it or until the chosen date: for a correlation the "
            "pair of entities, for an anomaly or a change point the entity. Claude sees it "
            "only when it asks for flagged findings too.</p>"
            "<form class=filters method=get>"
            f"<select name=type>{options}</select>"
            f"<label><input type=checkbox name=flagged value=1{' checked' if flagged else ''}>"
            " including flagged</label><button>Filter</button></form>"
        )
        until = "".join(
            f"<option value={d}>{f'{d} days' if d else 'for good'}</option>" for d in DISMISS_DAYS
        )

        def form(r: dict[str, Any]) -> str:
            if "dismissed" in (r.get("flags") or []):
                return "dismissed"
            related = r.get("related_entity_id") or ""
            return (
                f"<form class='filters row' method=post action='{prefix()}/findings/dismiss'>"
                f"<input type=hidden name=type value='{e(r['finding_type'])}'>"
                f"<input type=hidden name=entity value='{e(r['entity_id'])}'>"
                f"<input type=hidden name=related value='{e(related)}'>"
                "<input name=reason size=14 maxlength=200 placeholder='reason'>"
                f"<select name=days>{until}</select><button>Dismiss</button></form>"
            )

        # ADR 108 point 6: stored findings keep the zone they were computed in.
        # Read only when a row has a zone (rows come from self.data, so it is set).
        zones = {r["time_zone"] for r in rows if r.get("time_zone")}
        zone = self.data.timezone if zones and self.data is not None else None
        other = zones - {zone}
        if other:
            body += (
                "<p class=warn>Some findings were computed in another time zone than the "
                "current one: their hours, days and weeks follow the zone in the time zone "
                "column. The next analysis run computes them in the current zone.</p>"
            )
        if any(r.get("kept_since") for r in rows):
            body += (
                "<p class=warn>Findings with a time in the column last found are not from the "
                "last analysis: it found none of this type, which is unusual. They stay for at "
                "most 7 days.</p>"
            )
        # The action comes right after the type: the table is wider than the page and
        # scrolls sideways, so a last column is out of sight (macOS hides the scrollbar).
        body += f"<p class=muted>{len(rows)} (max 300)</p>" + table(
            [
                "type",
                "",
                "entity",
                "related",
                "window",
                "score",
                "q",
                "usefulness",
                "action",
                "flags",
                "period start",
                "time zone",
                "last found",
            ],
            [
                [
                    r["finding_type"],
                    form(r),
                    r["entity_id"],
                    r["related_entity_id"],
                    r["window_days"],
                    r["score"],
                    r["q_value"],
                    r.get("usefulness"),
                    r.get("action_category"),
                    r["flags"],
                    r["period_start"],
                    r.get("time_zone") if r.get("time_zone") != zone else None,
                    r.get("kept_since"),
                ]
                for r in rows
            ],
            {4, 5, 6, 7},
            trusted_html={1},
        )
        body += UNREPORTED_ANOMALIES + SEASON_ANOMALIES + limits_html(limits)
        body += self._confidence_html(
            await asyncio.to_thread(run_confidence, self.data) if self.data is not None else []
        )
        body += "<details><summary>Dismissed</summary>" + table(
            ["type", "entity", "related", "reason", "until", "by", "when", ""],
            [
                [
                    d.finding_type,
                    d.entity_id,
                    d.related_entity_id,
                    d.reason,
                    d.until,
                    d.dismissed_by,
                    d.dismissed_at,
                    (
                        f"<form method=post action='{prefix()}/findings/undo'>"
                        f"<input type=hidden name=id value='{d.id}'><button>Undo</button></form>"
                    )
                    if d.active()
                    else ("undone by " + e(d.revoked_by) if d.revoked_at else "expired"),
                ]
                for d in dismissed
            ],
            trusted_html={7},
        )
        return body + "</details>"

    @staticmethod
    def _confidence_html(runs: list[dict[str, Any]]) -> str:
        """Low-power indicator and area coverage of the last correlation runs (ADR 067)."""
        if not runs:
            return ""
        out = "<h2>Confidence of the correlations</h2>" + table(
            ["window", "run", "confidence", "reasons", "series", "entities", "with area"],
            [
                [
                    r["window_days"],
                    r["run_at"],
                    r["confidence"],
                    r["reasons"],
                    r["series"],
                    r["entities"],
                    r["group_coverage"],
                ]
                for r in runs
            ],
            {0, 4, 5, 6},
        )
        ungrouped = sorted({e for r in runs for e in (r.get("ungrouped") or [])})
        if any(r["confidence"] == "low" for r in runs):
            out += (
                "<p class=warn>Low power: with few series or few entities in an area the "
                "false correlations are strong ones with a shared cause the analysis cannot "
                "see, so a stricter threshold does not help. Assign the entities "
                "below to areas in Home Assistant; that measurably lowers the false "
                "findings.</p>"
            )
        if any(NO_PRESENCE in (r["reasons"] or []) for r in runs):
            out += (
                "<p class=warn>No presence entity was analysed. Whether someone is at home "
                "drives most of a household, and without an entity that says so (a person "
                "with the Home Assistant app on the phone, a presence sensor) many "
                "correlations share that cause. xomtra does not guess the occupancy: treat "
                "these correlations as hypotheses.</p>"
            )
        if ungrouped:
            out += (
                f"<details><summary>{len(ungrouped)} analysed entities without an area"
                "</summary><p>"
                + ", ".join(f"<code>{e(x)}</code>" for x in ungrouped[:500])
                + "</p></details>"
            )
        return out

    async def _drops(self) -> str:
        """Runs with far fewer findings than usual (ADR 165 part C)."""
        if self.data is None:
            return drops_html(None, can_confirm=False)
        done: list[Acknowledged] = []
        if self.analysis is not None:
            # Without the store the warning stays: it may be confirmed, but nobody knows.
            with suppress(SettingsStoreError):
                done = await asyncio.to_thread(self.analysis.acknowledged_drops)
        try:
            drops = open_drops(await asyncio.to_thread(current_drops, self.data), done)
        except duckdb.Error as err:
            logger.warning("History of the analysis not read: %s", type(err).__name__)
            return drops_html(None, can_confirm=False)
        return drops_html(drops, can_confirm=self.analysis is not None) + acknowledged_html(done)

    async def drop_acknowledge(self, request: Request, user: dict[str, Any]) -> Response:
        """The new number of findings is right (ADR 165 point 11): only for a run the
        warning shows now, once, with the numbers from the lake."""

        async def refused(text: str, status_code: int) -> Response:
            return await self.overview(
                request, user, note=f"<p class=bad>{text}</p>", status_code=status_code
            )

        form = await self._form(request)
        unavailable = "Not saved: the settings store or audit is unavailable."
        if self.analysis is None or self.data is None:
            return await refused(unavailable, 503)
        if form.get("confirm") != "1":
            return await refused("Tick the box to confirm.", 400)
        gone = "Nothing changed: the warning ended or somebody confirmed it already."
        reason = form.get("reason", "")[:200] or None
        try:
            done = await asyncio.to_thread(self.analysis.acknowledged_drops)
            drop = find(open_drops(await asyncio.to_thread(current_drops, self.data), done), form)
            if drop is None:
                return await refused(gone, 409)
            args = {**asdict(drop), "reason": reason}
            args |= {k: v.isoformat() for k, v in args.items() if isinstance(v, datetime)}
            # The audit first: no confirmation without its record. A second record says that
            # nothing was stored.
            await self._audit("drop_acknowledge", user, arguments=args)
            error: str | None = "store"
            try:
                stored = await asyncio.to_thread(
                    self.analysis.acknowledge_drop, drop, by=user.get("username"), reason=reason
                )
                error = None if stored else "already confirmed"
            finally:
                if error is not None:
                    with suppress(AuditError):
                        await self._audit(
                            "drop_acknowledge", user, outcome="error", arguments=args, error=error
                        )
            if not stored:
                return await refused(gone, 409)
        except (SettingsStoreError, AuditError, duckdb.Error):
            return await refused(unavailable, 503)
        return RedirectResponse(f"{prefix()}/", status_code=303)

    async def finding_dismiss(self, request: Request, user: dict[str, Any]) -> Response:
        form = await self._form(request)
        ftype = form.get("type", "")
        entity = form.get("entity", "")[:255]
        related = form.get("related", "")[:255] or None
        reason = form.get("reason", "")[:200] or None
        try:
            days = int(form.get("days", "0"))
        except ValueError:
            days = -1
        valid = ftype in FINDING_TYPES and entity and days in DISMISS_DAYS
        if ftype == "correlation" and not related:
            valid = False
        if not valid or self.analysis is None:
            return await self.overview(
                request, user, note="<p class=bad>Invalid finding.</p>", status_code=400
            )
        if ftype != "correlation":
            related = None
        until = datetime.now(UTC) + timedelta(days=days) if days else None
        try:
            new_id = await asyncio.to_thread(
                self.analysis.dismiss,
                ftype,
                entity,
                related,
                by=user.get("username"),
                reason=reason,
                until=until,
            )
            await self._audit(
                "finding_dismiss",
                user,
                arguments={
                    "id": new_id,
                    "type": ftype,
                    "entity_id": entity,
                    "related_entity_id": related,
                    "days": days,
                    "reason": reason,
                },
            )
        except (SettingsStoreError, AuditError):
            return await self.overview(
                request,
                user,
                note="<p class=bad>Not saved: the settings store or audit is unavailable.</p>",
                status_code=503,
            )
        return RedirectResponse(f"{prefix()}/", status_code=303)

    async def finding_undo(self, request: Request, user: dict[str, Any]) -> Response:
        try:
            dismissal_id = int((await self._form(request)).get("id", ""))
        except ValueError:
            dismissal_id = -1
        if self.analysis is None or dismissal_id < 0:
            return await self.overview(
                request, user, note="<p class=bad>Invalid request.</p>", status_code=400
            )
        try:
            done = await asyncio.to_thread(self.analysis.undo, dismissal_id, user.get("username"))
            await self._audit(
                "finding_undismiss",
                user,
                arguments={"id": dismissal_id},
                outcome="ok" if done else "error",
                error=None if done else "not found or already undone",
            )
        except (SettingsStoreError, AuditError):
            return await self.overview(
                request,
                user,
                note="<p class=bad>The settings store or audit is unavailable.</p>",
                status_code=503,
            )
        return RedirectResponse(f"{prefix()}/", status_code=303)

    # ---- personal tokens and client setup (local access, ADR 056/059) ---------------

    def _entra_note(self) -> str:
        """Who may use xomtra with Entra ID; for admins only, who give the roles."""
        if self.settings.auth_mode != "entra" or not view.current.get().admin:
            return ""
        return (
            "<p class=muted>With Entra ID, Entra says who someone is and xomtra gives the "
            f"role, on the page <a href='{prefix()}/users'>Users</a>.</p>"
        )

    def _local_only(self, user: dict[str, Any], title: str) -> Response | None:
        if self.settings.access_mode == "local" and self.tokens is not None:
            return None
        return HTMLResponse(page(title, self._local_only_note(), user.get("username")))

    def _tokens_only(self, user: dict[str, Any], title: str) -> Response | None:
        """Personal tokens: the local mode, and the public mode with HA sign-in, where
        /mcp takes them from the internet too (ADR 126 O16)."""
        if self._connectors_shown() and self.tokens is not None:
            return None
        return self._local_only(user, title)

    def _local_only_note(self) -> str:
        # With Entra ID the pointer to the local-access guide does not help, so it is left out.
        see = "" if self.settings.auth_mode == "entra" else ", see docs/setup/local-access.md"
        return (
            "<p class=warn>Personal tokens are used only in the local access mode "
            f"(<code>XOMTRA_ACCESS_MODE=local</code>{see}) and in the public mode with "
            "Home Assistant sign-in. "
            "In the public mode, Claude connects with OAuth (docs/setup/claude-connector.md)."
            "</p>" + self._entra_note()
        )

    async def _public_tokens(self, user: dict[str, Any]) -> Response | None:
        """AI assistants without personal tokens: the connector steps (with Entra ID
        without a pairing code), the note, and the connectors."""
        refused = self._tokens_only(user, "AI assistants")
        if refused is None:
            return None
        # Connectors have a pairing code only with HA sign-in; Entra ID confirms none.
        code = self._connectors_shown()
        sessions, failed = await self._connector_sessions(user)
        is_admin = ADMIN in (user.get("roles") or [])
        # The add-on has no connectors whatever access_mode says (ADR 070, review of #317).
        public = self.settings.access_mode == "public" and not self.ingress
        body = (
            self._pending(sessions, is_admin, user.get("principal"))
            + (self._internet_steps(code=code) if public else "")
            + self._local_only_note()
            + self._connector_list(sessions, failed, is_admin)
        )
        return HTMLResponse(page("AI assistants", body, user.get("username")))

    def _internet_steps(self, *, code: bool = True) -> str:
        """How a web assistant (Claude, Grok, ChatGPT) connects with OAuth (ADR 126):
        with HA sign-in and a pairing code, else (Entra ID) without one."""
        sign_in = (
            "<li>Sign in with your Home Assistant account.</li>"
            if code
            else "<li>Sign in with your Entra ID account.</li>"
        )
        last = (
            "<li>Ask in a new chat: call whoami on xomtra. You get a six-digit code.</li>"
            "<li>Within an hour, reload this page and enter the code in the card on top.</li>"
            if code
            else "<li>Ask in a new chat: call whoami on xomtra. It shows your name and role.</li>"
        )
        return (
            oauth_flow(code=code)
            + "<ol><li>Add a custom connector in Claude, Grok or ChatGPT.</li>"
            "<li>Enter this URL and leave client ID and secret empty:"
            f"<input id=url class=token readonly value='{e(self._endpoint())}'></li>"
            + sign_in
            + last
            + "</ol>"
        )

    def _lan_steps(self, form: str, public: bool) -> str:
        """How an app in the local network (Claude Desktop, Claude Code) connects with a
        personal token; the token works from the internet too in the public mode (O16)."""
        return (
            token_flow() + "<ol><li>Issue a token below, one per device.</li>"
            "<li>Copy it. It is shown only once.</li>"
            "<li>Paste it into the app. The next page shows how.</li>"
            "<li>Ask in a new chat: call whoami on xomtra. It shows your name and role.</li>"
            "<li>Revoke the token when you stop using the device.</li></ol>"
            + form
            + (
                "<p class=warn>The token also works from the internet. Keep its validity short.</p>"
                if public
                else ""
            )
        )

    @staticmethod
    def _via(chosen: str) -> str:
        """The choice of the public mode: links, so that it works without a script."""
        links = "".join(
            f"<a href='{prefix()}/tokens?via={key}'"
            f"{' aria-current=page' if key == chosen else ''}>{label}</a>"
            for key, label in (
                ("internet", "Access xomtra MCP from the internet (Claude, Grok, ChatGPT)"),
                ("lan", "Access xomtra MCP from your LAN (Claude Desktop, Claude Code, scripts)"),
            )
        )
        return f"<h2>Connect an AI assistant</h2><nav class=via>{links}</nav>"

    def _pending(self, sessions: list[Any], is_admin: bool, mine: str | None) -> str:
        """Connectors waiting for their pairing code, on top of the page (ADR 132). An
        admin sees everyone's: those of others are disconnected, not "not mine"."""
        now = datetime.now(UTC)
        disconnect = "access/disconnect" if is_admin else "connectors/disconnect"
        cards = "".join(
            f"<div class=row><span><b>{e(sess.name or sess.subject)}</b> · "
            f"{e(sess.platform or 'unknown host')}</span>"
            + self._confirm_form(sess.id, is_admin)
            + f"<form method=post action='{prefix()}/{disconnect}'>"
            f"<input type=hidden name=id value='{e(sess.id)}'>"
            f"<button class=secondary>{_not_mine(sess, mine)}</button></form></div>"
            for sess in sessions
            if sess.state == "pending"
            and sess.active(now)
            and sess.created_at > now - PENDING_HOURS
        )
        if not cards:
            return ""
        return (
            "<section class=pending><h2>An assistant is waiting for its code</h2>"
            "<p class=warn>Enter only a code from your own chat.</p>" + cards + "</section>"
        )

    async def tokens_page(self, request: Request, user: dict[str, Any]) -> Response:
        refused = await self._public_tokens(user)
        if refused is not None or self.tokens is None:
            return refused or Response(status_code=404)
        is_admin = ADMIN in (user.get("roles") or [])
        mine = user.get("principal")
        try:
            # Admins see every token, everyone else only their own (ADR 097 B5).
            items = await asyncio.to_thread(self.tokens.list, None if is_admin else mine or "")
        except TokenStoreError:
            return HTMLResponse(
                page("AI assistants", "<p class=bad>The token store is unavailable.</p>", None),
                503,
            )
        roles = await self._role_cards(is_admin)
        days = "".join(
            f"<option value={d}{' selected' if d == 90 else ''}>{d} days</option>"
            for d in TOKEN_DAYS
        )
        form = (
            f"<form id=issue class=filters method=post action='{prefix()}/tokens/issue'>"
            "<input name=description required maxlength=200 placeholder='device or app, "
            "e.g. Jana laptop, Claude Desktop'>"
            f"<label>expires <select name=days>{days}</select></label>"
            f"{roles}"
            "<button>Issue token</button></form>"
        )
        rows = []
        for t in items:
            action = (
                f"<form method=post action='{prefix()}/tokens/revoke'>"
                f"<input type=hidden name=id value='{e(t.id)}'><button>Revoke</button></form>"
                if t.active()
                else ("revoked" if t.revoked_at else "expired")
            )
            rows.append(
                [
                    t.id,
                    t.owner,
                    t.description,
                    _token_role(t.role, t.user_principal),
                    t.created_at,
                    t.expires_at,
                    t.last_used_at,
                    t.last_ip,
                    action,
                ]
            )
        listing = (
            "<h2>Personal tokens</h2>"
            + (
                "<p class=muted>Each device or app gets its own token. A token has your role "
                "in xomtra, like a long-lived token in Home Assistant; you can limit it to the "
                "role xomtra.Reader. A token is shown once; only its hash is stored. Revoked "
                "tokens and changed roles take effect within 30 seconds.</p>"
                if is_admin
                else ""
            )
        ) + table(
            [
                "id",
                "user",
                "description",
                "role",
                "created",
                "expires",
                "last used",
                "last address",
                "",
            ],
            rows,
            trusted_html={3, 8},
        )
        public = self._connectors_shown()
        sessions, failed = await self._connector_sessions(user)
        if public:
            # The public mode asks where the assistant runs (ADR 132): from the internet
            # (OAuth connector) by default, from the LAN with a personal token.
            via = "lan" if request.query_params.get("via") == "lan" else "internet"
            guide = self._via(via) + (
                self._lan_steps(form, public) if via == "lan" else self._internet_steps()
            )
        else:
            guide = self._lan_steps(form, public) + (
                "<p class=muted>Only assistants on a computer in your local network can "
                "connect. "
                f"<a href='{prefix()}/connect'>How to connect Claude and other MCP clients</a>"
                "</p>"
                if is_admin
                else ""
            )
        ownerless = sum(1 for t in items if t.user_principal is None and t.active())
        body = (
            (
                f"<p class=warn>{ownerless} active token(s) have no owner (issued before "
                "users had roles). They keep their fixed role until they end, 30 days "
                "after the upgrade at the latest (ADR 126): issue a new token for its user "
                "and revoke the old one.</p>"
                if ownerless and is_admin
                else ""
            )
            + self._pending(sessions, is_admin, user.get("principal"))
            + (self._entra_note() if is_admin else "")
            + guide
            + self._connector_list(sessions, failed, is_admin)
            + listing
            + (
                f"<p class=muted><a href='{prefix()}/platforms'>Allowed platforms</a>: only "
                "assistants of these platforms can be confirmed.</p>"
                if public and is_admin
                else ""
            )
        )
        return HTMLResponse(page("AI assistants", body, user.get("username")))

    async def _role_cards(self, is_admin: bool) -> str:
        """The role of a new token (ADR 097): an admin limits it to Reader (the default)
        or gives it the admin's own role. What a role sees is on the page MCP roles."""
        if not is_admin:
            return (
                "<input type=hidden name=role value=xomtra.Reader>"
                "<p class=muted>The token has your role, xomtra.Reader.</p>"
            )
        return (
            "<div class=rolecards>"
            "<label class=rolecard><span class=rolehead>"
            "<input type=radio name=role value=xomtra.Reader checked> "
            "<b>Limit to xomtra.Reader</b> <span class=badge>recommended</span></span>"
            f"<a href='{prefix()}{READER_ROLE_PATH}'>What the Reader sees</a></label>"
            "<label class=rolecard><span class=rolehead>"
            "<input type=radio name=role value=xomtra.Admin> <b>Your role, xomtra.Admin</b>"
            "</span>"
            "<span class=muted>A token is a long-lived key in the client. If it leaks, an "
            "Admin token reveals more. Use it only on your own device.</span></label>"
            "</div>"
        )

    async def _form(self, request: Request, limit: int = 10_000) -> dict[str, str]:
        raw = (await request.body())[:limit].decode(errors="replace")
        form = {k: v[0].strip() for k, v in parse_qs(raw).items() if v}
        if "reason" in form:  # free text, not validated; Postgres cannot store a NUL
            form["reason"] = form["reason"].replace("\0", "")
        return form

    async def token_issue(self, request: Request, user: dict[str, Any]) -> Response:
        refused = self._tokens_only(user, "AI assistants")
        if refused is not None or self.tokens is None:
            return refused or Response(status_code=404)
        form = await self._form(request)
        owner = str(user.get("name") or user.get("username") or user.get("sub") or "")[:100]
        description = form.get("description", "")[:200]
        # The token's cap: only an admin may leave it unlimited (ADR 097 B4).
        role = form.get("role", "") if ADMIN in (user.get("roles") or []) else READER
        try:
            days = int(form.get("days", "365"))
        except ValueError:
            days = -1
        if not owner or not description or role not in TOKEN_ROLES or days not in TOKEN_DAYS:
            return HTMLResponse(
                page("AI assistants", "<p class=bad>Fill in all fields.</p>", user.get("username")),
                400,
            )
        try:
            info, token = await asyncio.to_thread(
                self.tokens.issue,
                owner=owner,
                description=description,
                role=role,
                created_by=user.get("username"),
                expires_at=expiry(days),
                user_principal=user.get("principal"),
            )
            await self._audit(
                "token_issue",
                user,
                arguments={
                    "id": info.id,
                    "owner": owner,
                    "description": description,
                    "role": role,
                    "days": days,
                },
            )
        except (TokenStoreError, AuditError):
            return HTMLResponse(
                page(
                    "AI assistants",
                    "<p class=bad>Not issued: the token store or audit is unavailable.</p>",
                    user.get("username"),
                ),
                503,
            )
        body = (
            f"<p>Token <code>{e(info.id)}</code> for {e(owner)} ({e(description)}, {e(role)}). "
            "<strong>Copy it now, it is not shown again.</strong></p>"
            f"<p><input class=token readonly size=80 value='{e(token)}'></p>"
            + self._connect_help(token)
            + f"<p><a href='{prefix()}/tokens?via=lan'>Back to AI assistants</a></p>"
        )
        return HTMLResponse(page("New token", body, user.get("username")))

    async def token_revoke(self, request: Request, user: dict[str, Any]) -> Response:
        refused = self._tokens_only(user, "AI assistants")
        if refused is not None or self.tokens is None:
            return refused or Response(status_code=404)
        token_id = (await self._form(request)).get("id", "")[:40]
        try:
            if ADMIN not in (user.get("roles") or []):
                # Everyone else revokes only their own tokens (ADR 097 B5).
                own = await asyncio.to_thread(self.tokens.list, user.get("principal") or "")
                if token_id not in {t.id for t in own}:
                    token_id = ""
            done = bool(token_id) and await asyncio.to_thread(
                self.tokens.revoke, token_id, user.get("username")
            )
            await self._audit(
                "token_revoke",
                user,
                arguments={"id": token_id},
                outcome="ok" if done else "error",
                error=None if done else "not found or already revoked",
            )
        except (TokenStoreError, AuditError):
            return HTMLResponse(
                page(
                    "AI assistants",
                    "<p class=bad>The token store or audit is unavailable.</p>",
                    user.get("username"),
                ),
                503,
            )
        return RedirectResponse(f"{prefix()}/tokens", status_code=303)

    # ---- access of the Claude connector (ADR 081) ------------------------------------

    def has_access_page(self) -> bool:
        """The page Access: users and their roles in xomtra (ADR 097 B), with Home
        Assistant or Entra sign-in; behind Ingress the HA administrators are the users."""
        return self.settings.auth_mode in {"ha", "entra"} and not self.ingress

    def _access_refused(self, user: dict[str, Any]) -> Response | None:
        if not self.has_access_page():
            return RedirectResponse(f"{prefix()}/tokens", status_code=303)
        return None

    def _unavailable(self, title: str) -> Response:
        return HTMLResponse(
            page(title, "<p class=bad>The access store or audit is unavailable.</p>", None),
            503,
        )

    @staticmethod
    def _disconnect_form(subject: str) -> str:
        return (
            f"<form method=post action='{prefix()}/access/disconnect-user'>"
            f"<input type=hidden name=subject value='{e(subject)}'>"
            "<button>Disconnect everywhere</button></form>"
        )

    def _role_form(self, key: str, current: str | None, choices: tuple[str, ...]) -> str:
        options = "".join(
            f"<option value='{v}'{' selected' if (current or '') == v else ''}>"
            f"{v or 'no access'}</option>"
            for v in ("", *choices)
        )
        return (
            f"<form class=filters method=post action='{prefix()}/access/role'>"
            f"<input type=hidden name=id value='{e(key)}'>"
            f"<select name=role>{options}</select><button>Save</button></form>"
        )

    async def _ha_users_section(self) -> str:
        users = await asyncio.to_thread(self.access.ha_users)
        rows = []
        for u in users:
            if not u.is_active:
                control = "<span class=warn>removed or deactivated in Home Assistant</span>"
            elif u.is_admin:
                control = "xomtra.Admin (Home Assistant administrator)"
            else:
                control = self._role_form(u.ha_user_id, u.role, (READER,))
            rows.append([u.name, u.last_seen_at, control, self._disconnect_form(u.ha_user_id)])
        # Fresh as the connector sessions count it (ADR 098 O1, access.session_ends).
        fresh = datetime.now(UTC) - DIRECTORY_FRESH
        read = max((u.directory_at for u in users if u.directory_at is not None), default=None)
        listed = read is not None and read >= fresh
        # ADR 126 D: xomtra's own HA account is no administrator, so the list comes
        # from the sign-ins of HA's administrators here (and the button).
        if self.ingress:  # the Supervisor's token lists them (no sign-in here)
            directory = (
                "<p class=muted>xomtra reads the users of Home Assistant every 5 minutes: "
                "removed or deactivated users and changed administrator rights take effect "
                "within minutes.</p>"
                if listed
                else "<p class=warn>xomtra does not see the users of Home Assistant. When "
                "you remove or deactivate someone in Home Assistant, also click Disconnect "
                "everywhere for them here.</p>"
            )
        else:
            directory = await self._directory_age_warning() + self._directory_note(
                read, listed=listed
            )
        return (
            "<h2>Home Assistant users</h2>"
            "<p class=muted>Home Assistant says who someone is, xomtra gives the role. "
            "Home Assistant administrators always have the role xomtra.Admin. Other users "
            "get no access until you give them the role xomtra.Reader here: then they sign "
            "in to this admin GUI for their own MCP tokens only. A user appears in this "
            "list after their first sign-in.</p>"
            + directory
            + table(["user", "last seen", "role", ""], rows, trusted_html={2, 3})
        )

    async def _directory_age_warning(self) -> str:
        """ADR 126 O13: from day 5 of the directory's age, before the deadlines bite
        (Admin as Reader after 7 days, no access after 30); only with the HA sign-in."""
        if self.settings.auth_mode != "ha":
            return ""
        try:
            listed = await asyncio.to_thread(self.access.ha_directory_listed_at)
        except AccessStoreError:
            logger.warning("The age of the Home Assistant user list could not be read")
            return (
                "<p class=warn>The age of the list of Home Assistant users could not be "
                "read (the database is unavailable).</p>"
            )
        age = datetime.now(UTC) - listed if listed is not None else None
        if age is not None and age < DIRECTORY_WARN:
            return ""
        read = f"was last read {age.days} days ago" if age is not None else "was never read"
        return (
            f"<p class=warn>The list of Home Assistant users {e(read)}. "
            "After 7 days administrators of xomtra act as xomtra.Reader, after 30 "
            "days nobody has access (only whoami). An administrator of Home Assistant "
            f"signs in here to read it: <a href='{prefix()}/login?start=1'>Refresh the list "
            "of users</a>.</p>"
        )

    def _directory_note(self, read: datetime | None, *, listed: bool) -> str:
        return (
            "<p class=muted>xomtra reads the users of Home Assistant whenever an "
            "administrator of Home Assistant signs in here: removed or deactivated users "
            "and changed administrator rights take effect then. Last read: "
            f"<strong>{e(str(read))}</strong>.</p>"
            if listed
            else "<p class=warn>xomtra does not see the users of Home Assistant: no "
            "administrator of Home Assistant signed in here recently. When you remove or "
            "deactivate someone in Home Assistant, also click Disconnect everywhere for "
            "them here, or refresh the list.</p>"
        ) + (
            f"<p><a class=button href='{prefix()}/login?start=1'>Refresh the list of "
            "users</a> <span class=muted>(signs you in with Home Assistant again)</span></p>"
        )

    async def _entra_users_section(self, user: dict[str, Any]) -> str:
        users = await asyncio.to_thread(self.access.entra_users)
        rows = []
        for u in users:
            control = (
                f"{e(u.role or 'no access')} <span class=muted>(you)</span>"
                if u.principal == user.get("principal")
                else self._role_form(u.principal, u.role, (READER, ADMIN))
            )
            rows.append(
                [
                    u.name or u.principal,
                    u.username,
                    u.last_seen_at,
                    control,
                    self._disconnect_form(u.principal.removeprefix("entra:")),
                ]
            )
        return (
            "<h2>Entra ID users</h2>"
            "<p class=muted>Entra ID says who someone is, xomtra gives the role; app roles "
            "in Entra give no role in xomtra and are not needed. A user appears in this "
            "list after their first sign-in and has no access until you give them a role "
            "here. You cannot change your own role.</p>"
            + table(["user", "account", "last seen", "role", ""], rows, trusted_html={3, 4})
        )

    async def roles_page(self, request: Request, user: dict[str, Any]) -> Response:
        """MCP roles: the only place that says what a role may see over MCP. The roles
        are built in (ADR 097); xomtra.Admin is fixed, xomtra.Reader is set on its tab."""
        rows = [
            [
                "xomtra.Admin",
                "Sees everything, also people, locations, security devices and state attributes.",
                "fixed",
            ],
            [
                "xomtra.Reader",
                "Measurements, statistics, the catalog and findings; what is "
                "hidden from it is set on its tab.",
                f"<a href='{prefix()}{READER_ROLE_PATH}'>Change what is hidden</a>",
            ],
        ]
        body = (
            "<p class=muted>A user has one role; their MCP tokens and connectors "
            "have the same role. An admin may limit a token to xomtra.Reader.</p>"
            + table(["role", "sees", ""], rows, trusted_html={2})
            + "<p class=muted>As in the built-in policy; a policy file set with "
            "XOMTRA_POLICY_FILE can change it.</p>"
        )
        return HTMLResponse(page("MCP roles", body, user.get("username")))

    async def reader_redirect(self, request: Request, user: dict[str, Any]) -> Response:
        """The page Hidden from Reader became MCP roles > xomtra.Reader (HLD kap. 12);
        behind the role check, so another role gets 403, not where it leads."""
        return RedirectResponse(f"{prefix()}{READER_ROLE_PATH}", status_code=301)

    async def users_page(self, request: Request, user: dict[str, Any]) -> Response:
        """Users: who may use xomtra and with which role (Docker with HA or Entra)."""
        refused = self._access_refused(user)
        if refused is not None:
            return refused
        entra = self.settings.auth_mode == "entra"
        try:
            users = (
                await self._entra_users_section(user) if entra else await self._ha_users_section()
            )
        except AccessStoreError:
            return self._unavailable("Users")
        return HTMLResponse(page("Users", users, user.get("username")))

    async def access_page(self, request: Request, user: dict[str, Any]) -> Response:
        """The page Access became Users (HLD kap. 12). The route checks the role first,
        so another role gets 403, not where it leads."""
        refused = self._access_refused(user)
        return refused or RedirectResponse(f"{prefix()}/users", status_code=301)

    async def platforms_page(self, request: Request, user: dict[str, Any]) -> Response:
        """ADR 126 O14: the callback hosts whose OAuth connectors may be confirmed."""
        try:
            items = await asyncio.to_thread(self.access.platforms)
        except AccessStoreError:
            return self._unavailable("Allowed platforms")
        rows = []
        for item in items:
            switch = "Switch off" if item.enabled else "Switch on"
            remove = (
                ""
                if item.host == LOOPBACK
                else self._platform_form(item.host, "remove", "Remove platform")
            )
            rows.append(
                [
                    platform_label(item.host),
                    "switched on" if item.enabled else "switched off",
                    item.changed_at,
                    item.changed_by,
                    self._platform_form(item.host, "off" if item.enabled else "on", switch)
                    + remove,
                ]
            )
        body = (
            "<p class=muted>An AI platform connects to xomtra as an OAuth connector. Any "
            "platform may register; only a connector whose sign-in returns to a host "
            "switched on here can be confirmed. Hosts match exactly, without subdomains. "
            "Switching a host off or removing it stops new confirmations; connectors "
            "already confirmed keep working until you disconnect them. Personal tokens do "
            "not depend on this list.</p>"
            + table(["platform", "state", "changed", "by", ""], rows, trusted_html={4})
            + f"<form class=filters method=post action='{prefix()}/platforms'>"
            "<input type=hidden name=action value=on>"
            "<input name=host required maxlength=253 placeholder='host, e.g. claude.ai'>"
            "<button>Add platform</button></form>"
            "<p class=warn>Add only the host of a platform you use. Anyone signed in to "
            "xomtra can then confirm a connector of that platform with their own role, "
            "and the platform sees the data of that role.</p>"
            "<p class=warn>Switch local apps on only if you use one. Any program on a "
            "computer that signs in to xomtra could then have its connector confirmed with "
            "the role of the person who confirms it.</p>"
        )
        return HTMLResponse(page("Allowed platforms", body, user.get("username")))

    @staticmethod
    def _platform_form(host: str, action: str, label: str) -> str:
        return (
            f"<form method=post action='{prefix()}/platforms'>"
            f"<input type=hidden name=host value='{e(host)}'>"
            f"<input type=hidden name=action value={action}><button>{label}</button></form>"
        )

    async def platforms_post(self, request: Request, user: dict[str, Any]) -> Response:
        form = await self._form(request)
        action, typed = form.get("action", ""), form.get("host", "")
        # Checked whole: a long value is refused, never cut to a host (N272-3).
        host = host_name(typed) if len(typed) <= 300 else None
        try:
            if action not in {"on", "off", "remove"} or host is None:
                # A refused attempt is recorded too, without a change.
                await self._audit(
                    "platform",
                    user,
                    decision="denied",
                    outcome="error",
                    error="not a host or action",
                    arguments={"host": typed[:253], "action": action[:20]},
                )
                body = "<p class=bad>Not a host name: give only the host, e.g. claude.ai.</p>"
                return HTMLResponse(page("Allowed platforms", body, None), 400)
            args = {"host": host, "action": action}
            # Recorded before the change: with the audit down nothing changes.
            await self._audit("platform_attempt", user, arguments=args)
            if action == "remove":
                result = await asyncio.to_thread(self.access.remove_platform, host)
            else:
                done = await asyncio.to_thread(
                    self.access.set_platform, host, action == "on", user.get("username")
                )
                result = "ok" if done else "invalid"
            await self._audit(
                "platform",
                user,
                arguments=args,
                outcome="ok" if result == "ok" else "error",
                error=None if result == "ok" else result,
            )
        except (AccessStoreError, AuditError):
            return self._unavailable("Allowed platforms")
        return RedirectResponse(f"{prefix()}/platforms", status_code=303)

    def _connectors_shown(self) -> bool:
        """Connectors have sessions only in the public mode with HA sign-in (ADR 098)."""
        return (
            self.settings.access_mode == "public"
            and self.settings.auth_mode == "ha"
            and not self.ingress
        )

    async def _connector_sessions(self, user: dict[str, Any]) -> tuple[list[Any], str]:
        """Signed-in connectors: every connector for admins, the own ones for everyone
        else (ADR 126 E); none where connectors have no sessions. The second value is the
        error to show instead of them."""
        is_admin = ADMIN in (user.get("roles") or [])
        mine = user.get("principal")
        if not self._connectors_shown() or (not is_admin and not mine):
            return [], ""
        try:
            # Everyone else's own connectors by owner, not from the newest of all (N-047).
            return await asyncio.to_thread(self.access.sessions, None if is_admin else mine), ""
        except AccessStoreError:
            return [], "<p class=bad>The access store or audit is unavailable.</p>"

    async def _connectors(self, user: dict[str, Any]) -> str:
        """The connectors of ``user`` as on the page AI assistants."""
        sessions, failed = await self._connector_sessions(user)
        return self._connector_list(sessions, failed, ADMIN in (user.get("roles") or []))

    def _connector_list(self, sessions: list[Any], failed: str, is_admin: bool) -> str:
        """Signed-in connectors on the page AI assistants; empty where connectors have no
        sessions, and for everyone else than an admin without one."""
        if failed or not self._connectors_shown():
            return failed
        return self._connectors_section(sessions, is_admin) if sessions or is_admin else ""

    def _confirm_form(self, session_id: str, is_admin: bool) -> str:
        """The pairing code of a pending connector and, for admins, its role (O9: Reader
        by default). Everyone else confirms with their own role."""
        roles = (
            "<label>role <select name=role>"
            f"<option value={READER} selected>{READER}</option>"
            f"<option value={ADMIN}>{ADMIN}</option></select></label>"
            if is_admin
            else ""
        )
        return (
            f"<form class=filters method=post action='{prefix()}/connectors/confirm'>"
            f"<input type=hidden name=id value='{e(session_id)}'>"
            "<input name=code required inputmode=numeric autocomplete=off maxlength=12 "
            "pattern='[0-9 ]{6,12}' placeholder='pairing code'>"
            f"{roles}<button>Confirm</button></form>"
        )

    def _connectors_section(self, sessions: list[Any], is_admin: bool = True) -> str:
        now = datetime.now(UTC)
        # Admins disconnect any connector; everyone else only their own.
        disconnect = "access/disconnect" if is_admin else "connectors/disconnect"
        session_rows = []
        for sess in sessions:
            pending = sess.state == "pending"
            if sess.active(now):
                # A pending one is confirmed in the card on top of the page.
                action = (
                    f"<form method=post action='{prefix()}/{disconnect}'>"
                    f"<input type=hidden name=id value='{e(sess.id)}'>"
                    "<button>Disconnect</button></form>"
                )
            else:
                action = "disconnected" if sess.revoked_at else "ended"
            session_rows.append(
                [
                    sess.name or sess.subject,
                    sess.platform or "unknown host",
                    ("pending" if pending else "confirmed") if sess.active(now) else "",
                    sess.role,
                    sess.created_at,
                    sess.expires_at,
                    sess.last_used_at,
                    action,
                ]
            )
        mfa = (
            "Two-factor authentication in Home Assistant is required for connectors "
            "and the admin GUI."
            if self.settings.ha_require_mfa
            else "Two-factor authentication in Home Assistant is not required "
            "(XOMTRA_HA_REQUIRE_MFA=false)."
        )
        return (
            "<h2>Connected assistants</h2>"
            + table(
                ["user", "platform", "state", "role", "signed in", "ends", "last used", ""],
                session_rows,
                trusted_html={7},
            )
            + "<details><summary>How sign-in works</summary>"
            "<p class=muted>Each sign-in of a connector (Claude, Grok or another "
            "platform), newest first. xomtra "
            "keeps no Home Assistant token of the user: it is revoked right after the "
            "sign-in. Disconnect stops a sign-in within a minute.</p>"
            "<p class=muted>A pending connector has no access. Confirm it within an hour "
            "with the six-digit pairing code that the connector showed you; only a "
            "connector of an allowed platform can be confirmed. After five wrong codes it "
            "is disconnected.</p>"
            "<p class=warn>Copy a pairing code only from your own chat with the assistant. "
            "Never enter a code that someone else sent you: it would give them your "
            "access.</p>"
            f"<p class=muted>{e(mfa)}</p>"
            "<p class=muted>Sign-in lifetime in days: "
            f"<strong>{self.settings.session_days}</strong></p>"
            "<p class=muted>While xomtra does not see the users of Home Assistant, a "
            "sign-in ends 30 days after it started at the latest.</p>"
            "<p class=muted>After it, the user connects again from a network where the "
            "browser reaches Home Assistant.</p></details>"
        )

    async def access_role(self, request: Request, user: dict[str, Any]) -> Response:
        refused = self._access_refused(user)
        if refused is not None:
            return refused
        form = await self._form(request)
        key, role = form.get("id", "")[:200], form.get("role", "")
        entra = self.settings.auth_mode == "entra"
        choices = ("", READER, ADMIN) if entra else ("", READER)
        if role not in choices or (entra and key == user.get("principal")):
            return HTMLResponse(page("Users", "<p class=bad>Not allowed.</p>", None), 400)
        try:
            try:
                if entra:
                    # The caller's own role is checked again under the lock (L1).
                    done = await asyncio.to_thread(
                        self.access.set_entra_user_role,
                        key,
                        role or None,
                        user.get("username"),
                        user.get("principal"),
                    )
                else:
                    done = await asyncio.to_thread(
                        self.access.set_ha_user_role, key, role or None, user.get("username")
                    )
            except RoleChangeRefused as refused:
                await self._audit(
                    "access_role",
                    user,
                    decision="denied",
                    outcome="denied",
                    arguments={"user": key, "role": role or None},
                    error=str(refused),
                )
                return HTMLResponse(page("Users", "<p class=bad>Not allowed.</p>", None), 403)
            except LastAdminError:
                await self._audit(
                    "access_role",
                    user,
                    decision="denied",
                    outcome="denied",
                    arguments={"user": key, "role": role or None},
                    error="the last active admin",
                )
                return HTMLResponse(
                    page(
                        "Users",
                        "<p class=bad>This is the last active admin of xomtra: give another "
                        "user the role xomtra.Admin first.</p>",
                        None,
                    ),
                    409,
                )
            await self._audit(
                "access_role",
                user,
                arguments={"user": key, "role": role or None},
                outcome="ok" if done else "error",
                error=None if done else "unknown user",
            )
        except (AccessStoreError, AuditError):
            return self._unavailable("Users")
        return RedirectResponse(f"{prefix()}/users", status_code=303)

    async def access_disconnect(self, request: Request, user: dict[str, Any]) -> Response:
        refused = self._access_refused(user)
        if refused is not None:
            return refused
        session_id = (await self._form(request)).get("id", "")[:128]
        try:
            done = await asyncio.to_thread(
                # Attribution names the user, not the HA display name (N-047).
                self.access.revoke_session,
                session_id,
                user.get("principal"),
            )
            await self._audit(
                "access_disconnect",
                user,
                arguments={"session": session_id},
                outcome="ok" if done else "error",
                error=None if done else "not found or already disconnected",
            )
        except (AccessStoreError, AuditError):
            return self._unavailable("Users")
        return RedirectResponse(f"{prefix()}/tokens", status_code=303)

    async def connector_confirm(self, request: Request, user: dict[str, Any]) -> Response:
        """Confirms a pending connector with its pairing code (ADR 126 E). The caller is
        the signed-in user of this session, never a form field (L2 of #274)."""
        if not self._connectors_shown():
            return RedirectResponse(f"{prefix()}/tokens", status_code=303)
        form = await self._form(request)
        session_id = form.get("id", "")[:128]
        code = "".join(form.get("code", "").split())
        roles = user.get("roles") or []
        # Admins choose the role; everyone else confirms with their own (ADR 127).
        role = form.get("role", "") if ADMIN in roles else next(iter(roles), "")
        args = {"session": session_id, "role": role}
        try:
            if not PAIRING_CODE.fullmatch(code):
                # Not a code: refused here, the database does not count it (L4 of #274).
                result = "code"
            elif role not in TOKEN_ROLES:
                result = "unknown_role"
            else:
                await self._audit("connector_confirm_attempt", user, arguments=args)
                try:
                    result = await asyncio.to_thread(
                        self.access.confirm_session,
                        session_id,
                        code,
                        role,
                        # Attribution names the user, not the HA display name (N277-2).
                        user.get("principal"),
                        user.get("principal"),
                    )
                except AccessStoreError:
                    # The attempt gets its answer also when the store fails.
                    with suppress(AuditError):
                        await self._audit_confirmed(user, session_id, {**args, "result": "store"})
                    raise
            await self._audit_confirmed(user, session_id, {**args, "result": result})
        except (AccessStoreError, AuditError):
            return self._unavailable("AI assistants")
        if result == "ok":
            return RedirectResponse(f"{prefix()}/tokens", status_code=303)
        why = CONFIRM_REFUSED.get(result, "The connector cannot be confirmed.")
        body = f"<p class=bad>{e(why)}</p><p><a href='{prefix()}/tokens'>Back to tokens</a></p>"
        return HTMLResponse(page("AI assistants", body, user.get("username")), 400)

    async def _audit_confirmed(
        self, user: dict[str, Any], session_id: str, args: dict[str, Any]
    ) -> None:
        """The answer of a confirmation. If it cannot be written after a confirmation,
        the connector is disconnected again: no confirmed connector without its record
        (the attempt is already recorded)."""
        result = args["result"]
        try:
            await self._audit(
                "connector_confirm",
                user,
                decision="allowed" if result == "ok" else "denied",
                outcome="ok" if result == "ok" else "denied",
                arguments=args,
                error=None if result == "ok" else result,
            )
        except AuditError:
            if result == "ok":
                try:
                    await asyncio.to_thread(
                        self.access.revoke_session, session_id, "audit unavailable"
                    )
                except AccessStoreError:
                    # Neither the audit nor the database: the log is the only record left.
                    logger.exception(
                        "Connector %s confirmed without its audit record and not "
                        "disconnected: disconnect it on AI assistants",
                        session_id,
                    )
            raise

    async def connector_disconnect(self, request: Request, user: dict[str, Any]) -> Response:
        """Disconnects one of the user's own connectors (ADR 126 E)."""
        if not self._connectors_shown():
            return RedirectResponse(f"{prefix()}/tokens", status_code=303)
        session_id = (await self._form(request)).get("id", "")[:128]
        mine = user.get("principal")
        try:
            # Recorded before the change, as the confirmation: no audit, no disconnect.
            await self._audit(
                "connector_disconnect_attempt", user, arguments={"session": session_id}
            )
            own = (
                {s.id for s in await asyncio.to_thread(self.access.sessions, mine)}
                if mine
                else set()
            )
            done = session_id in own and await asyncio.to_thread(
                self.access.revoke_session, session_id, mine
            )
            await self._audit(
                "connector_disconnect",
                user,
                arguments={"session": session_id},
                outcome="ok" if done else "error",
                error=None if done else "not found, not yours or already disconnected",
            )
        except (AccessStoreError, AuditError):
            return self._unavailable("AI assistants")
        return RedirectResponse(f"{prefix()}/tokens", status_code=303)

    async def access_disconnect_user(self, request: Request, user: dict[str, Any]) -> Response:
        """Ends every session of a user: admin GUI and Claude connector (ADR 098 N1.1)."""
        refused = self._access_refused(user)
        if refused is not None:
            return refused
        subject = (await self._form(request)).get("subject", "")[:200]
        try:
            count = (
                await asyncio.to_thread(
                    self.access.revoke_user_sessions, subject, user.get("principal")
                )
                if subject
                else 0
            )
            await self._audit(
                "access_disconnect_user",
                user,
                arguments={"subject": subject, "sessions": count},
            )
        except (AccessStoreError, AuditError):
            return self._unavailable("Users")
        return RedirectResponse(f"{prefix()}/users", status_code=303)

    def _endpoint(self) -> str:
        """MCP endpoint for clients: the setting, else (Ingress) the HA host on :8000."""
        if self.settings.mcp_url is None and (guess := view.current.get().endpoint):
            return guess
        return self.settings.endpoint

    def _bundles_ca(self) -> bool:
        """The extension carries the server's own CA (local access with Caddy's CA)."""
        return self.settings.access_mode == "local" and self.settings.local_ca_url is not None

    async def _local_ca(self) -> bytes | None:
        """Root certificate of the server's own CA, None when it cannot be read."""
        url = self.settings.local_ca_url
        if not self._bundles_ca() or url is None:
            return None
        try:
            async with httpx2.AsyncClient(timeout=5, trust_env=False) as client:
                response = await client.get(str(url))
            response.raise_for_status()
        except httpx2.HTTPError as err:
            logger.warning("Cannot read the local CA certificate from %s: %s", url, err)
            return None
        if not is_ca_pem(response.content):
            logger.warning("The local CA certificate from %s is not a PEM certificate", url)
            return None
        return response.content

    def _connect_help(self, token: str | None = None) -> str:
        url = self._endpoint()
        tok = token or "xmt_..."
        origin = urlparse(url)
        ca = f"{origin.scheme}://{origin.netloc}/xomtra-ca.crt"
        # The own certificate exists only in the local mode; a public one needs no hint.
        tls = origin.scheme == "https" and self.settings.access_mode == "local"
        pinned = tls and self._bundles_ca()
        server = json.dumps(
            {
                "mcpServers": {
                    "xomtra": {
                        "type": "http",
                        "url": url,
                        "headers": {"Authorization": f"Bearer {tok}"},
                    }
                }
            },
            indent=2,
        )
        download = (
            f"<p><a class=button href='{prefix()}/connect/{MCPB_FILENAME}' "
            f"download='{MCPB_FILENAME}'>Download for Claude Desktop</a></p>"
        )
        return (
            "<h2>Claude Desktop</h2>"
            + download
            + "<ol>"
            + (
                f"<li>Open the downloaded {MCPB_FILENAME}: Claude Desktop shows the extension. "
                f"The address <code>{e(url)}</code> and the certificate of this server are "
                "filled in; the extension trusts only this certificate, so nothing has to "
                "be imported into the computer.</li>"
                "<li>Paste the token and install. The token is not part of the file, "
                "Claude Desktop keeps it as a secret.</li></ol>"
                if pinned
                else f"<li>Open the downloaded {MCPB_FILENAME}: Claude Desktop shows the "
                f"extension and asks for the token. The address <code>{e(url)}</code> is "
                "filled in.</li>"
            )
            + (
                ""
                if pinned
                else "<li>Paste the token. If your browser warned about the certificate of this "
                "server (xomtra's own certificate), this is required for Claude Desktop: "
                f"also download <a href='{e(ca)}'>xomtra-ca.crt</a> and select it "
                "as <em>Certificate of the server</em>.</li></ol>"
                if tls
                else "<li>Paste the token. The address uses plain http://, so "
                "<em>Allow unencrypted http://</em> is checked; keep it.</li></ol>"
                if origin.scheme == "http"
                else "<li>Paste the token.</li></ol>"
            )
            + "<h2>Claude Code</h2>"
            f"<pre>claude mcp add --transport http xomtra {e(url)} \\\n"
            f'  --header "Authorization: Bearer {e(tok)}"</pre>'
            + (
                "<p class=muted>With the server's own certificate, start Claude Code with "
                "<code>NODE_EXTRA_CA_CERTS=/path/to/xomtra-ca.crt</code>.</p>"
                if tls
                else ""
            )
            + "<h2>Other MCP clients</h2>"
            "<p>Streamable HTTP endpoint with a bearer token, e.g.:</p>"
            f"<pre>{e(server)}</pre>"
        )

    async def connect_page(self, request: Request, user: dict[str, Any]) -> Response:
        refused = self._tokens_only(user, "Connect clients")
        if refused is not None:
            return refused
        note = "" if self._connectors_shown() else CLIENTS_NOTE
        body = (
            f"<p>Issue a personal token on <a href='{prefix()}/tokens?via=lan'>AI assistants"
            "</a> first, one per person and device.</p>" + note + self._connect_help()
        )
        return HTMLResponse(page("Connect clients", body, user.get("username")))

    async def mcpb(self, request: Request, user: dict[str, Any]) -> Response:
        endpoint = self._endpoint()
        ca = await self._local_ca() if urlparse(endpoint).scheme == "https" else None
        data = build_mcpb(endpoint, ca_pem=ca)
        return Response(
            data,
            # Not application/zip: Safari then saves it as .zip.
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{MCPB_FILENAME}"; '
                f"filename*=UTF-8''{quote(MCPB_FILENAME)}"
            },
        )

    # ---- app -----------------------------------------------------------------------

    # ---- first-start setup (ADR 077) ---------------------------------------------------

    def _setup_form(self, code: str, current: HAConnection | None, error: str | None) -> str:
        url = current.url if current else ""
        keep = (
            "<p class=muted>Leave the token empty to keep the stored one. A changed address "
            "needs the token again.</p>"
            if current
            else ""
        )
        return (
            (f"<p class=bad>{e(error)}</p>" if error else "")
            + "<p>xomtra reads your Home Assistant with a long-lived access token of its own"
            " user. In Home Assistant, create a user for xomtra (it must not be an"
            " administrator), sign in as that user and create a long-lived access token on"
            " its profile page (Security tab).</p>"
            f"<form class=filters method=post action='{prefix()}{setup.PATH}'>"
            + (f"<input type=hidden name=code value='{e(code)}'>" if code else "")
            + "<label>Home Assistant URL <input name=url required maxlength=300 size=40 "
            f"placeholder='http://192.168.1.10:8123' value='{e(url)}'></label>"
            "<label>Long-lived access token <input name=token type=password maxlength=1000 "
            f"size=40 autocomplete=new-password spellcheck=false{'' if current else ' required'}>"
            "</label>"
            "<button>Connect</button></form>"
            + keep
            + "<p class=muted>The address must be reachable from this server (not only from"
            " your browser). The token is stored encrypted in xomtra's database.</p>"
        )

    async def _admin_or_none(self, request: Request) -> dict[str, Any] | None:
        """The signed-in admin, or None (pages that also take the one-time setup code)."""
        try:
            user = await self.user(request)
        except AccessStoreError:
            return None
        if user is None or ADMIN not in (user.get("roles") or []):
            return None
        # These routes have no role wrapper: the role checked here gives the admin menu.
        view.current.set(replace(view.current.get(), admin=True))
        return user

    async def _setup_code_ok(self, code: str) -> bool:
        """A valid one-time setup code (ADR 098 N4); slows down guessing."""
        if not code:
            return False
        try:
            ok = await asyncio.to_thread(self.codes.valid, code, bootstrap.SETUP)
        except BootstrapError:
            ok = False
        if not ok:
            await asyncio.sleep(1)
        return ok

    def _setup_actor(self, user: dict[str, Any] | None) -> dict[str, Any]:
        return user or {"sub": "setup-code", "username": "setup", "roles": [], "idp": "setup"}

    async def setup_page(self, request: Request) -> Response:  # noqa: PLR0911 - one exit per case
        title = "Connect Home Assistant"
        if self.ingress or not (self.ha.storable or self.ha.from_env):
            return Response("Not found", status_code=404)
        user = await self._admin_or_none(request)
        who = user.get("username") if user else None
        if self.ha.from_env:
            body = (
                "<p>The Home Assistant connection is set in the environment "
                "(<code>XOMTRA_HA_URL</code>, <code>XOMTRA_HA_TOKEN</code> in .env). Change "
                "it there and restart xomtra.</p>"
            )
            return HTMLResponse(page(title, body, who), headers=self.headers)
        current = await asyncio.to_thread(self.ha.get)
        form = await self._form(request) if request.method == "POST" else {}
        code = form.get("code") or request.query_params.get("code", "")
        by_code = current is None and await self._setup_code_ok(code)
        if user is None and not by_code:
            if current is not None:
                return RedirectResponse(f"{prefix()}/login", status_code=303)
            body = (
                ("<p class=bad>This setup code is not valid.</p>" if code else "")
                + "<p>xomtra is not connected to Home Assistant yet. Open the setup link from "
                "the server, or enter its code here:</p>"
                "<pre>docker compose exec admin xomtra-admin setup-link</pre>"
                f"<form class=filters method=get action='{prefix()}{setup.PATH}'>"
                "<input name=code required maxlength=64 size=44 placeholder='XXXX-XXXX-XXXX-XXXX-…'"
                " autocomplete=off><button>Continue</button></form>"
            )
            return HTMLResponse(page(title, body, None), 403 if code else 200, headers=self.headers)
        if request.method == "POST":
            if not self._same_origin(request):
                return Response("Cross-site request refused", status_code=403)
            return await self._setup_save(form, user, code if by_code else "", current)
        body = self._setup_form(code if by_code else "", current, None)
        return HTMLResponse(page(title, body, who), headers=self.headers)

    async def _setup_save(
        self,
        form: dict[str, str],
        user: dict[str, Any] | None,
        code: str,
        current: HAConnection | None,
    ) -> Response:
        title = "Connect Home Assistant"
        who = user.get("username") if user else None
        # A token has no whitespace: a line break or space copied with it (a wrapped
        # terminal line, a trailing newline) would make Home Assistant reject it.
        token = "".join(form.get("token", "").split())
        try:
            url = normalize_url(form.get("url", ""))
        except ValueError as err:
            body = self._setup_form(code, current, str(err))
            return HTMLResponse(page(title, body, who), 400, headers=self.headers)
        # The stored token goes only to the address it is stored for: an admin of xomtra
        # need not be an administrator of Home Assistant (Entra ID), and a changed
        # address could take the long-lived token, which controls the house (G1).
        stored = not token and current is not None and _same_ha_url(url, current.url)
        if stored and current is not None:
            token = current.token
        if not token:
            if current is not None:
                await self._setup_refused(user, url, "denied", "new address without a token")
            error = (
                "A new address needs the access token again."
                if current
                else "Enter the access token."
            )
            body = self._setup_form(code, current, error)
            return HTMLResponse(page(title, body, who), 400, headers=self.headers)
        ha = await status.ha_status(url, token)
        if not (ha.get("ok") or ha.get("data_admin") or stored) and (
            with_port := _default_ha_port(url)
        ):
            # Without a port the address means 80/443, where often something else answers
            # (and may even refuse the token); Home Assistant itself listens on 8123.
            retry = await status.ha_status(with_port, token)
            if retry.get("ok") or retry.get("data_admin"):
                url, ha = with_port, retry
            else:
                ha["hint"] = (
                    "The address has no port. Home Assistant normally listens on the port "
                    "8123, for example http://192.168.1.10:8123."
                )
        if not ha.get("ok"):
            outcome = "denied" if ha.get("data_admin") else "error"
            await self._setup_refused(user, url, outcome, str(ha.get("error") or "not reached"))
            body = (
                connection_error(ha) + data_account_help(ha) + self._setup_form(code, current, None)
            )
            return HTMLResponse(page(title, body, who), 400, headers=self.headers)
        actor = self._setup_actor(user)
        refused = await self._setup_instance(url, token, ha, actor, code=code, current=current)
        if refused is not None:
            return refused
        try:
            await self._store_connection(url, token, ha["version"], actor)
        except (AuditError, StoreError) as err:
            logger.warning("Setup not saved: %s", err)
            body = self._setup_form(code, current, "Not saved: the database is unavailable.")
            return HTMLResponse(page(title, body, who), 503, headers=self.headers)
        if code:
            try:  # used up: the page needs a sign-in from now on anyway (ADR 098 N4)
                await asyncio.to_thread(self.codes.use, code, bootstrap.SETUP, url)
            except BootstrapError:
                logger.warning("The one-time setup code could not be marked as used")
        logger.info(
            "Home Assistant %s connected at %s by %s", ha["version"], url, actor["username"]
        )
        next_step = (
            f"<p><a href='{prefix()}/ha'>Back to Home Assistant</a></p>"
            if user
            else "<p>Now sign in with your Home Assistant administrator account: "
            f"<a href='{prefix()}/login'>Sign in</a></p>"
        )
        body = (
            "<p class=ok>Home Assistant is connected.</p>"
            + cards(
                [
                    ("Home Assistant", ha_host(url), "ok"),
                    ("Entities in HA", ha.get("entities"), ""),
                ]
            )
            + "<p>xomtra starts loading the history now; the first findings come after the "
            "next nightly run.</p>" + next_step
        )
        return HTMLResponse(page(title, body, who), headers=self.headers)

    async def _setup_refused(
        self,
        user: dict[str, Any] | None,
        url: str,
        outcome: str,
        error: str,
        *,
        action: str = "setup",
        **arguments: Any,
    ) -> None:
        """Audits a connection that was not saved (the address, never the token); an
        unavailable audit only logs, the page still refuses."""
        try:
            await self._audit(
                action,
                self._setup_actor(user),
                decision="denied" if outcome == "denied" else "allowed",
                outcome=outcome,
                error=error[:200],
                arguments={"url": url, **arguments},
            )
        except AuditError:
            logger.warning("A refused Home Assistant connection was not audited")

    async def _store_connection(
        self, url: str, token: str, ha_version: str | None, actor: dict[str, Any]
    ) -> None:
        await self._audit("setup", actor, arguments={"url": url, "ha_version": ha_version})
        await asyncio.to_thread(
            functools.partial(
                save_connection,
                str(self.settings.audit_dsn),
                str(self._settings_key()),
                url,
                token,
                ha_version=ha_version,
                by=str(actor["username"]),
            )
        )
        self.ha.invalidate()

    def _settings_key(self) -> str | None:
        key = self.settings.settings_key
        return key.get_secret_value() if key else None

    # ---- the Home Assistant instance of the data (ADR 096) ----------------------------

    async def _setup_instance(  # noqa: PLR0911 - one exit per case
        self,
        url: str,
        token: str,
        ha: dict[str, Any],
        actor: dict[str, Any],
        *,
        code: str,
        current: HAConnection | None,
    ) -> Response | None:
        """None if the new connection may be stored; else the page that asks or refuses."""
        store = self.reset.store
        if store is None:
            return None
        title = "Connect Home Assistant"
        who = actor.get("username") if actor.get("idp") != "setup" else None
        try:
            identity = await status.ha_identity(url, token)
        except DataAccountError as err:
            outcome = "denied" if isinstance(err, DataAccountAdminError) else "error"
            await self._setup_refused(actor, url, outcome, status.explain(err))
            body = data_account_refused(err) + self._setup_form(code, current, None)
            return HTMLResponse(page(title, body, who), 502, headers=self.headers)
        if identity is None:
            body = (
                "<p class=bad>Home Assistant answered, but its devices and entities could not "
                "be read to recognise the instance. Try again.</p>"
            ) + self._setup_form(code, current, None)
            return HTMLResponse(page(title, body, who), 502, headers=self.headers)
        try:
            verdict = await asyncio.to_thread(
                functools.partial(
                    ha_instance.check,
                    store,
                    identity,
                    url,
                    by=str(actor.get("username") or "admin"),
                    lake_fp=self._lake_fp,
                    record_conflict=False,
                )
            )
        except InstanceStoreError as err:
            logger.warning("%s", err)
            body = self._setup_form(code, current, "Not saved: the database is unavailable.")
            return HTMLResponse(page(title, body, who), 503, headers=self.headers)
        if verdict.status == "resetting":
            body = (
                "<p class=warn>The data are being dropped right now. Connect Home Assistant "
                "again when the reset has finished.</p>"
            )
            return HTMLResponse(page(title, body, who), 409, headers=self.headers)
        if verdict.ok:
            return None
        state = await self.reset.state()
        key = self._settings_key()
        if state is None or not key:
            body = self._setup_form(code, current, "Not saved: the database is unavailable.")
            return HTMLResponse(page(title, body, who), 503, headers=self.headers)
        pending = seal(key, json.dumps({"url": url, "token": token, "v": ha.get("version")}))
        await self._audit(
            "instance_reset",
            actor,
            arguments={
                "step": "other_instance",
                "url": url,
                "location_name": identity.location_name,
                "data_instance": state.id,
            },
        )
        body = self.reset.ask(state, Target(identity, url, pending, code), from_setup=True)
        return HTMLResponse(page(title, body, who), 409, headers=self.headers)

    async def _run_limits(self) -> Limits | None:
        """The limits of the last analysis run, or ``None`` (no lake, no run, or an
        error: the page then shows no box instead of failing)."""
        if self.data is None:
            return None
        try:
            return await asyncio.to_thread(run_limits, self.data)
        except Exception:  # the box must not take the page down
            logger.warning("reading the analysis limits failed", exc_info=True)
            return None

    def _instance_banner(self, state: ha_instance.Binding | None) -> str:
        if state is None:
            return ""
        link = f"<a href='{prefix()}{INSTANCE_PATH}'>HA instance</a>"
        if state.resetting or self.reset.running:
            return (
                "<p class=warn>The data are being dropped; nothing is written meanwhile. "
                f"{link}</p>"
            )
        if state.conflict_at:
            return (
                "<p class='bad loud'>Another Home Assistant instance answers at the connection."
                "<span class=more>xomtra writes nothing new until the connection points to the "
                f"instance of the data again, or until you start over: {link}</span></p>"
            )
        return ""

    def _after_reset(self) -> None:
        self.ha.invalidate()
        self._ha_login_built = None

    async def instance_page(self, request: Request, user: dict[str, Any]) -> Response:
        state = await self.reset.state()
        try:
            body = await self.reset.page_body(state, conflict_link=True)
        except InstanceStoreError as err:
            logger.warning("%s", err)
            body = "<p class=bad>The instance binding is unavailable.</p>"
        return HTMLResponse(page(INSTANCE_TITLE, body, user.get("username")))

    async def _reset_target(
        self, form: dict[str, str], current: HAConnection | None
    ) -> tuple[str, str, str | None, str] | Response:
        """URL, token and version of the instance to start over with, and the sealed
        pending connection; or the page that says why there is none."""
        blob = form.get("pending", "")
        if blob:
            key = self._settings_key()
            raw = unseal(key, blob, PENDING_TTL) if key else None
            if raw is None:
                body = (
                    "<p class=bad>This question has expired. Enter the Home Assistant "
                    f"connection again: <a href='{prefix()}{setup.PATH}'>Connect Home "
                    "Assistant</a></p>"
                )
                return HTMLResponse(page(INSTANCE_TITLE, body, None), 400, headers=self.headers)
            pending = json.loads(raw)
            return str(pending["url"]), str(pending["token"]), pending.get("v"), blob
        if current is None:
            body = "<p class=bad>xomtra is not connected to Home Assistant.</p>"
            return HTMLResponse(page(INSTANCE_TITLE, body, None), 400, headers=self.headers)
        return current.url, current.token, None, ""

    async def instance_reset(  # noqa: PLR0911, PLR0912, PLR0915 - one exit per case
        self, request: Request
    ) -> Response:
        """The question and the steps of a reset (ADR 096); admins, or the setup code
        while no connection is stored (data copied from another installation)."""
        user = await self._admin_or_none(request)
        if user is None and self.ingress:
            return self._ingress_refused()
        form = await self._form(request)
        current = await asyncio.to_thread(self.ha.get)
        code = form.get("code", "")
        by_code = user is None and current is None and await self._setup_code_ok(code)
        if user is None and not by_code:
            return RedirectResponse(f"{prefix()}/login", status_code=303)
        allowed = await self._post_allowed(request, user) if user else self._same_origin(request)
        if not allowed:
            return Response("Cross-site request refused", status_code=403)
        if self.reset.store is None:
            return Response("Not found", status_code=404)
        actor = user or self._setup_actor(None)
        who = user.get("username") if user else None

        def show(body: str, status_code: int = 200) -> Response:
            return HTMLResponse(page(INSTANCE_TITLE, body, who), status_code, headers=self.headers)

        found = await self._reset_target(form, current)
        if isinstance(found, Response):
            return found
        url, token, version, pending = found
        try:
            identity: Identity | None = await status.ha_identity(url, token)
        except DataAccountError as err:
            outcome = "denied" if isinstance(err, DataAccountAdminError) else "error"
            await self._setup_refused(
                user,
                url,
                outcome,
                status.explain(err),
                action="instance_reset",
                step=form.get("step", "ask")[:20],
            )
            return show(data_account_refused(err) + "<p>Nothing changed.</p>", 502)
        state = await self.reset.state()
        if identity is None or state is None:
            return show(
                "<p class=bad>Home Assistant or the database cannot be reached now; nothing "
                "changed. Try again.</p>",
                502,
            )
        back = (
            f"<p><a href='{prefix()}/ha'>Back to Home Assistant</a></p>"
            if user
            else f"<p><a href='{prefix()}{setup.PATH}'>Connect Home Assistant</a></p>"
        )
        if self.reset.running or state.resetting:
            return show(
                "<p class=warn>A reset of the data is running.</p>"
                f"<p><a href='{prefix()}{INSTANCE_PATH}'>HA instance</a></p>",
                409,
            )
        target = Target(identity, url, pending, code if by_code else "")
        if not self.reset.differs(state, identity):
            if pending:
                await self._store_connection(url, token, version, actor)
            return show(
                "<p class=ok>This is the Home Assistant instance of the data; nothing was "
                f"dropped.<span class=more><code>{e(url)}</code></span></p>" + back
            )
        step = form.get("step", "ask")
        backup = form.get("backup", "")
        audit_args = {"step": step, "url": url, "location_name": identity.location_name}
        if step == "ask":
            return show(self.reset.ask(state, target, from_setup=bool(pending)))
        if step == "keep":
            await self._audit("instance_reset", actor, decision="denied", arguments=audit_args)
            note = (
                "The new connection was not stored."
                if pending
                else "xomtra keeps the data and writes nothing new until the connection "
                "points to the instance of the data again."
            )
            return show(f"<p class=ok>Nothing changed. {note}</p>" + back)
        if step == "backup":
            await self._audit("instance_reset", actor, arguments=audit_args)
            return show(self.reset.backup(target))
        if backup not in BACKUP_CHOICES:
            return show(self.reset.backup(target), 400)
        lang = view.current.get().lang
        if step == "final":
            await self._audit("instance_reset", actor, arguments={**audit_args, "backup": backup})
            return show(self.reset.final(target, backup, lang))
        if step != "run":
            return Response("Unknown step", status_code=400)
        if not confirmed(form.get("word", "")):
            return show(self.reset.final(target, backup, lang, "The word does not match."), 400)
        save = (
            functools.partial(self._store_connection, url, token, version, actor)
            if pending
            else None
        )
        try:
            await self.reset.start(state, target, backup, actor, save=save, done=self._after_reset)
        except ResetRunningError:
            return show("<p class=warn>A reset of the data is running.</p>", 409)
        except (InstanceStoreError, AuditError) as err:
            logger.warning("Reset not started: %s", err)
            return show("<p class=bad>Not started: the database is unavailable.</p>", 503)
        if user:
            return RedirectResponse(f"{prefix()}{INSTANCE_PATH}", status_code=303)
        return show(
            "<p class=warn>The data are being dropped; this takes about a minute.</p>"
            "<p>Now sign in with your Home Assistant administrator account: "
            f"<a href='{prefix()}/login'>Sign in</a></p>"
        )

    def build(self) -> ASGIApp:
        async def css(_: Request) -> Response:
            return Response(CSS, media_type="text/css", headers={"Cache-Control": "max-age=3600"})

        async def asset(request: Request) -> Response:
            name = request.path_params.get("name") or request.url.path.rsplit("/", 1)[-1]
            if name not in STATIC_TYPES:
                return Response("Not found", status_code=404)
            return Response(
                (STATIC / name).read_bytes(),
                media_type=STATIC_TYPES[name],
                headers={"Cache-Control": "max-age=86400"},
            )

        async def healthz(_: Request) -> Response:
            return JSONResponse({"status": "ok"})

        async def root(_: Request) -> Response:
            return RedirectResponse(f"{prefix()}/", status_code=308)

        p = self.protected
        routes = [
            Route("/healthz", healthz),
            Route(PREFIX, root),
            # The overview sends every other role to its tokens (see _role_refused).
            Route(f"{PREFIX}/", p("overview", self.overview)),
            Route(f"{PREFIX}/diagnostics", p("diagnostics", self.download_diagnostics)),
            Route(f"{PREFIX}/catalog", p("catalog", self.catalog)),
            Route(f"{PREFIX}/drift", p("drift", self.drift)),
            Route(f"{PREFIX}/retention", p("retention", self.retention)),
            Route(
                f"{PREFIX}/retention",
                p("retention_setting", self.retention_post, audit=False),
                methods=["POST"],
            ),
            Route(f"{PREFIX}/audit", p("audit", self.audit_page)),
            Route(f"{PREFIX}/ha", p("ha", self.ha_page)),
            Route(f"{PREFIX}{INSTANCE_PATH}", p("instance", self.instance_page)),
            Route(f"{PREFIX}{INSTANCE_RESET_PATH}", self.instance_reset, methods=["POST"]),
            Route(f"{PREFIX}/analysis", p("analysis", self.analysis_page)),
            Route(
                f"{PREFIX}/analysis",
                p("analysis_setting", self.analysis_post, audit=False),
                methods=["POST"],
            ),
            Route(
                f"{PREFIX}{TIME_ZONE_PATH}",
                p("time_zone_setting", self.time_zone_post, audit=False),
                methods=["POST"],
            ),
            Route(
                f"{PREFIX}{NEWS_PATH}",
                p("news_setting", self.news_post, audit=False),
                methods=["POST"],
            ),
            Route(
                f"{PREFIX}{NEWS_CHECK_PATH}",
                p("news_check_now", self.news_check_post, audit=False),
                methods=["POST"],
            ),
            Route(f"{PREFIX}/answers", p("answers", self.answers.show)),
            Route(
                f"{PREFIX}/answers",
                p("answers_change", self.answers.post, audit=False),
                methods=["POST"],
            ),
            Route(f"{PREFIX}/answers/export", p("answers_export", self.answers.export)),
            Route(f"{PREFIX}/findings", p("findings", self.findings_page)),
            Route(
                f"{PREFIX}/findings/dismiss",
                p("finding_dismiss", self.finding_dismiss, audit=False),
                methods=["POST"],
            ),
            Route(
                f"{PREFIX}{DROP_PATH}",
                p("drop_acknowledge", self.drop_acknowledge, audit=False),
                methods=["POST"],
            ),
            Route(
                f"{PREFIX}/findings/undo",
                p("finding_undismiss", self.finding_undo, audit=False),
                methods=["POST"],
            ),
            # Every other role: only their own tokens and how to connect (ADR 097 B7).
            Route(f"{PREFIX}/tokens", p("tokens", self.tokens_page, roles=EVERY_ROLE)),
            Route(
                f"{PREFIX}/tokens/issue",
                p("token_issue", self.token_issue, audit=False, roles=EVERY_ROLE),
                methods=["POST"],
            ),
            Route(
                f"{PREFIX}/tokens/revoke",
                p("token_revoke", self.token_revoke, audit=False, roles=EVERY_ROLE),
                methods=["POST"],
            ),
            Route(f"{PREFIX}/users", p("users", self.users_page)),
            Route(f"{PREFIX}/access", p("access", self.access_page)),
            Route(f"{PREFIX}/platforms", p("platforms", self.platforms_page)),
            Route(
                f"{PREFIX}/platforms",
                p("platform", self.platforms_post, audit=False),
                methods=["POST"],
            ),
            Route(
                f"{PREFIX}/access/role",
                p("access_role", self.access_role, audit=False),
                methods=["POST"],
            ),
            Route(
                f"{PREFIX}/access/disconnect",
                p("access_disconnect", self.access_disconnect, audit=False),
                methods=["POST"],
            ),
            Route(
                f"{PREFIX}/access/disconnect-user",
                p("access_disconnect_user", self.access_disconnect_user, audit=False),
                methods=["POST"],
            ),
            Route(
                f"{PREFIX}/connectors/confirm",
                p("connector_confirm", self.connector_confirm, audit=False, roles=EVERY_ROLE),
                methods=["POST"],
            ),
            Route(
                f"{PREFIX}/connectors/disconnect",
                p(
                    "connector_disconnect",
                    self.connector_disconnect,
                    audit=False,
                    roles=EVERY_ROLE,
                ),
                methods=["POST"],
            ),
            Route(f"{PREFIX}/roles", p("roles", self.roles_page)),
            # The gate name "reader" stays with the page, so the audit keeps its name.
            Route(f"{PREFIX}{READER_ROLE_PATH}", p("reader", self.reader.show)),
            Route(f"{PREFIX}{READER_PATH}", p("reader_redirect", self.reader_redirect)),
            Route(
                f"{PREFIX}{READER_PATH}",
                p("reader_filter", self.reader.post, audit=False),
                methods=["POST"],
            ),
            Route(f"{PREFIX}/connect", p("connect", self.connect_page, roles=EVERY_ROLE)),
            Route(
                f"{PREFIX}/connect/{MCPB_FILENAME}",
                p("download_mcpb", self.mcpb, roles=EVERY_ROLE),
            ),
            Route(f"{PREFIX}/static.css", css),
            Route(f"{PREFIX}/fonts/{{name}}", asset),
            Route(f"{PREFIX}/favicon.svg", asset),
            Route(f"{PREFIX}/ui.js", asset),
            Route(f"{PREFIX}/tips.json", asset),
            Route(f"{PREFIX}/login", self.login),
            Route(f"{PREFIX}{setup.PATH}", self.setup_page, methods=["GET", "POST"]),
            Route(f"{PREFIX}/auth/callback", self.callback),
            Route(f"{PREFIX}/auth/check", self.check),
            Route(f"{PREFIX}/logout", self.logout, methods=["POST"]),
            Route(f"{PREFIX}{SIGNED_OUT_PATH}", self.signed_out),
        ]

        @contextlib.asynccontextmanager
        async def lifespan(_: Starlette) -> AsyncIterator[None]:
            job = await self.start_news()  # before any task, so nothing leaks if it fails
            tasks = [asyncio.create_task(self._directory_loop())] if self.syncs_directory() else []
            if job is not None:
                tasks.append(asyncio.create_task(job.run()))
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

        return RequestView(
            Starlette(routes=routes, lifespan=lifespan), self.settings, self.has_access_page()
        )

    # ---- News channel (ADR 075) -------------------------------------------------------

    def _news_card(self, store: Any) -> NewsCard:
        s = self.settings
        if store is None and s.audit_dsn and s.news:
            store = card_store(s.audit_dsn)
        return NewsCard(
            store,
            self._audit,
            self._form,
            news=s.news,
            news_count=s.news_count,
            version=__version__,
            edition=news_edition(s.edition),
        )

    async def start_news(self) -> NewsJob | None:
        """The news job; with ``XOMTRA_NEWS=false`` only an audit record of that."""
        s = self.settings

        async def audit(tool: str, arguments: dict[str, Any]) -> None:
            await self._audit(tool, None, arguments=arguments)

        job = build_job(
            s.audit_dsn,
            audit,
            enabled=s.news,
            count_enabled=s.news_count,
            version=__version__,
            xomtra_edition=s.edition,
        )
        if job is None:
            try:  # best effort: nothing is sent anyway
                await audit("news_config", {"news": s.news, "news_count": s.news_count})
            except Exception:
                logger.warning("news: off, and the audit record of that was not stored")
        self._news_job = job
        return job

    # ---- HA's user directory (ADR 098) ---------------------------------------------

    def syncs_directory(self) -> bool:
        """Sign-in with HA or Ingress: sessions and tokens follow HA's user states
        (ADR 098); behind Ingress it also corrects administrators recorded before by the
        old fail-open check."""
        return self.settings.auth_mode in {"ha", "ingress"}

    async def sync_directory(self) -> int | None:
        """Record HA's users for the MCP server, which holds no HA token (ADR 098).

        Only behind Ingress, where the Supervisor's token lists them; elsewhere xomtra's
        own account is no administrator (ADR 126 D) and the list comes from the sign-ins
        of HA's administrators. Otherwise (or with HA unreachable) nothing changes and
        None is returned.
        """
        if not self.ingress:
            return None
        users = await self._directory.users()
        if not users:
            return None
        return await self._record_directory(users)

    async def _record_directory(self, users: dict[str, DirectoryUser]) -> int | None:
        entries = [DirectoryEntry(u.id, u.is_active, u.is_admin) for u in users.values()]
        try:
            return await asyncio.to_thread(self.access.ha_directory_sync, entries)
        except AccessStoreError:
            logger.warning("Home Assistant users could not be recorded")
            return None

    async def _directory_of_sign_in(
        self, ha_user: HAUser, users: dict[str, DirectoryUser] | None
    ) -> None:
        """HA's users listed at an HA administrator's sign-in: recorded and audited
        (counts only); a failed listing (None) is audited as an error. A sign-in that
        the two-factor rule refuses (ADR 115) records nothing."""
        if self.settings.ha_require_mfa and not ha_user.mfa:
            return
        if not users:
            try:
                await self._audit(
                    "ha_directory",
                    None,
                    outcome="error",
                    error="Home Assistant users could not be listed",
                    arguments={"source": "sign_in"},
                )
            except Exception:
                logger.warning("A failed refresh of Home Assistant's users was not audited")
            return
        recorded = await self._record_directory(users)
        arguments = {
            "source": "sign_in",
            "listed": len(users),
            "inactive": sum(not u.is_active for u in users.values()),
            "admins": sum(u.is_admin for u in users.values()),
            "recorded": recorded,
        }
        try:
            await self._audit(
                "ha_directory",
                None,
                outcome="ok" if recorded is not None else "error",
                arguments=arguments,
            )
        except Exception:
            logger.warning("A refresh of Home Assistant's users was not audited")

    async def _audit_unrevoked(self, ha_user: HAUser | None) -> None:
        """ADR 126 D: a sign-in whose HA token could not be revoked is audited, also when
        the user could not be read (subject unknown). Never raises: it runs while the
        sign-in's own error, if any, is on its way."""
        who = {"sub": ha_user.id, "username": ha_user.name, "idp": "ha"} if ha_user else None
        try:
            await self._audit(
                "login", who, outcome="error", error="Home Assistant token not revoked"
            )
        except Exception:
            logger.warning("An unrevoked Home Assistant token was not audited")

    async def _directory_loop(self) -> None:
        while True:
            await self._directory_deadlines()
            await self.sync_directory()
            await asyncio.sleep(DIRECTORY_SECONDS)

    def directory_deadlines(self) -> bool:
        """ADR 126 O13: the deadlines of the directory hold in every mode but Ingress (the
        add-on, where the Supervisor lists it, HLD 9): fail-closed for any other mode."""
        return self.settings.auth_mode != "ingress"

    async def _directory_deadlines(self) -> None:
        """Sets the deadlines with every listing, so a failure is retried (the database's
        default is on); a change of the value is audited."""
        enabled = self.directory_deadlines()
        try:
            changed = await asyncio.to_thread(self.access.ha_directory_deadlines, enabled)
        except AccessStoreError:
            logger.warning("The deadlines of Home Assistant's user directory were not set")
            return
        if changed:
            try:
                await self._audit("ha_directory_deadlines", None, arguments={"enabled": enabled})
            except Exception:
                logger.warning("A change of the directory's deadlines was not audited")

    async def _ha_connection(self) -> tuple[str, str] | None:
        conn = await asyncio.to_thread(self.ha.get)
        return (conn.url, conn.token) if conn is not None else None


def _lang(scope: Scope) -> str:
    if scope["type"] != "http":
        return "en"
    headers = Headers(scope=scope)
    cookies = SimpleCookie()
    with suppress(CookieError):
        cookies.load(headers.get("cookie", ""))
    cookie = cookies.get(i18n.COOKIE)
    return i18n.pick(cookie.value if cookie else None, headers.get("accept-language"))


class RequestView:
    """Sets the per-request :class:`View`; behind Ingress also guards the entry.

    With ``auth_mode=ingress`` only the Supervisor's proxy may call the GUI (its
    X-Remote-User-* headers sign the user in), and the app sees its paths without the
    ``/admin`` prefix, which is put back here so that the routes stay the same.
    """

    def __init__(self, app: ASGIApp, settings: AdminSettings, access_page: bool) -> None:
        self.app = app
        self.ingress = settings.auth_mode == "ingress"
        self.proxy = settings.ingress_proxy
        self.base = View(access=access_page)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        lang = _lang(scope)
        if scope["type"] != "http" or not self.ingress or scope["path"] == "/healthz":
            token = view.current.set(replace(self.base, lang=lang))
            try:
                await self.app(scope, receive, send)
            finally:
                view.current.reset(token)
            return
        client = scope.get("client")
        if not client or not _same_address(client[0], self.proxy):
            await Response("Only Home Assistant Ingress", status_code=403)(scope, receive, send)
            return
        ingress_path = Headers(scope=scope).get("x-ingress-path", "")
        if not INGRESS_PATH.fullmatch(ingress_path):
            await Response("Missing X-Ingress-Path", status_code=400)(scope, receive, send)
            return
        path = scope["path"] if scope["path"].startswith("/") else "/" + scope["path"]
        scope = dict(scope)
        scope["path"] = PREFIX + path
        scope["raw_path"] = PREFIX.encode() + scope.get("raw_path", path.encode())
        host = Headers(scope=scope).get("x-forwarded-host", "").split(",")[0].strip()
        hostname = urlparse(f"//{host}").hostname if host else None
        endpoint = f"http://{_url_host(hostname)}:{MCP_PORT}/mcp" if hostname else None
        token = view.current.set(
            View(
                prefix=ingress_path,
                access=False,
                sign_out=False,
                endpoint=endpoint,
                lang=lang,
            )
        )
        try:
            await self.app(scope, receive, send)
        finally:
            view.current.reset(token)
