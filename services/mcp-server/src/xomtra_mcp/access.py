"""Who may use the Claude connector with a Home Assistant account, and for how long (ADR 081).

* **Access list:** HA administrators (and the owner) always get the admin role. Other HA
  users get no access until an admin of xomtra gives them a role in the admin GUI. Every
  HA user who tries to sign in is recorded, so the admin sees who is waiting.
* **Sessions:** one row per sign-in of the connector, keyed by the id of the Home
  Assistant refresh token of that sign-in (the ``iss`` of HA's access tokens). xomtra
  revokes that HA token right after the sign-in, so no HA token of the user stays in
  xomtra; the session row is what keeps the connector working. It ends
  ``XOMTRA_SESSION_DAYS`` after the sign-in (default 180), at the latest 30 days after it
  while xomtra does not see HA's user directory (ADR 098 O1, :func:`session_ends`), when
  an admin disconnects it in the GUI, or when the user is removed, deactivated or loses
  access in HA.

Both live in the schema ``access`` of the audit database. The MCP server's role may only
call ``access.ha_user_seen_connector()``, ``access.session_touch()`` and
``access.session_check()`` (SECURITY DEFINER): it records a new user and the name and time
of a sign-in, and may lower but never raise the admin flag or reactivate a user. The
admin GUI's role lists, sets roles and disconnects (no DELETE: history stays) and records
HA's user directory (``access.ha_directory_sync()``, ADR 098): the MCP server holds no
HA token, so the admin GUI, which is not exposed to the internet, lists HA's users.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from xomtra_mcp.platforms import DEFAULTS as DEFAULT_PLATFORMS
from xomtra_mcp.platforms import LOOPBACK, Platform, callback_platform, host_name

DEFAULT_SESSION_DAYS = 180
# ADR 098 O1: without HA's user directory a removed or deactivated HA user would keep the
# connector, so a sign-in then lasts at most this many days. The directory counts while
# the admin GUI listed the user within DIRECTORY_FRESH (it lists every 5 minutes).
# The audit database applies the same rule (access.session_ends, migration 0007).
NO_DIRECTORY_SESSION_DAYS = 30
DIRECTORY_FRESH = timedelta(hours=24)  # fixed hours, as in SQL (no calendar days)
# ADR 126 C, O13: how long HA's user directory carries a role (access.owner_role).
DIRECTORY_ADMIN_DAYS = timedelta(days=7)
DIRECTORY_USER_DAYS = timedelta(days=30)
DIRECTORY_WARN = timedelta(days=5)  # the admin GUI warns from day 5
# server_info warns this many days before a session ends.
WARN_DAYS = 14
ADMIN = "xomtra.Admin"
READER = "xomtra.Reader"
ROLES = (READER, ADMIN)
# Session kinds: the Claude connector (MCP server) and the admin GUI (ADR 098 N5).
CONNECTOR = "connector"
# ADR 126 E: a connector stays pending at most an hour; its six-digit pairing code is
# stored as a hash bound to the session (migration 0012).
PENDING_HOURS = timedelta(hours=1)
PAIRING_CODE = re.compile(r"[0-9]{6}")


def pairing_hash(session_id: str, code: str) -> str:
    return hashlib.sha256(f"{session_id}:{code}".encode()).hexdigest()


def pairing_code(key: bytes, session_id: str) -> str:
    """The six-digit pairing code of a connector (ADR 126 C): derived from the session
    id with the MCP server's own key, so it is never stored and only the connector that
    holds the session sees it; the database keeps only :func:`pairing_hash`."""
    digest = hmac.new(key, f"xomtra-pairing:{session_id}".encode(), hashlib.sha256).digest()
    return f"{int.from_bytes(digest[:8], 'big') % 1_000_000:06d}"


_HASH = re.compile(r"[0-9a-f]{64}")


# The longest callback a connector is recorded with (access.session_touch, 0013).
CALLBACK_MAX = 2000


def _new_connector_refused(callback: str | None, pairing: str | None) -> str | None:
    """Why access.session_touch refuses a new connector with a callback (0013)."""
    if callback_platform(callback) is None or len(callback or "") > CALLBACK_MAX:
        return "a connector needs an https or loopback callback"
    if pairing is None or not _HASH.fullmatch(pairing):
        return "a connector needs the hash of its pairing code"
    return None


ADMIN_GUI = "admin"


def principal(idp: str | None, subject: str | None) -> str | None:
    """The user of xomtra behind an identity (ADR 097 B): ``ha:<HA user id>`` for Home
    Assistant (sign-in or Ingress), ``entra:<tenant id>:<object id>`` for Entra ID."""
    if not subject:
        return None
    if idp in {"ha", "ha-ingress"}:
        return f"ha:{subject}"
    if idp == "entra" and subject.count(":") == 1:
        return f"entra:{subject}"
    return None


def session_ends(
    idp: str,
    created_at: datetime,
    expires_at: datetime,
    directory_at: datetime | None,
    now: datetime | None = None,
) -> datetime:
    """When a connector sign-in ends (ADR 098 O1): at ``expires_at`` while HA's user
    directory lists the user, else at the latest 30 days after the sign-in. Worked out at
    every check, so the end follows the directory as it appears or goes away."""
    now = now or datetime.now(UTC)
    if idp != "ha" or (directory_at is not None and directory_at >= now - DIRECTORY_FRESH):
        return expires_at
    return min(expires_at, created_at + timedelta(days=NO_DIRECTORY_SESSION_DAYS))


def capped(role: str | None, cap: str | None) -> str | None:
    """The role of a token: its user's role, at most its cap (ADR 097 B); none without
    either (as access.effective_role)."""
    if role is None or cap is None:
        return None
    if cap == ADMIN:
        return role
    return cap if role == ADMIN else role


class AccessStoreError(RuntimeError):
    """The access store is unavailable."""


class LastAdminError(ValueError):
    """The change would leave no active xomtra.Admin (ADR 126 A2)."""


#: The caller of a role change made by the one-time setup link (it may only make an
#: admin); every other change names the admin who makes it (review of #268).
SETUP_CODE = "setup:one-time-code"


class RoleChangeRefused(ValueError):  # noqa: N818
    """A role change refused: the caller is no xomtra.Admin any more, or the role is
    unknown (review of #268, L1 and L2)."""


@dataclass(slots=True)
class HAUserAccess:
    ha_user_id: str
    name: str
    role: str | None
    first_seen_at: datetime
    last_seen_at: datetime | None = None
    changed_at: datetime | None = None
    changed_by: str | None = None
    is_admin: bool = False
    # HA's user directory as the admin GUI last listed it (ADR 098).
    is_active: bool = True
    directory_at: datetime | None = None


@dataclass(slots=True)
class SessionInfo:
    id: str
    idp: str
    subject: str
    name: str | None
    created_at: datetime
    expires_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    revoked_by: str | None = None
    kind: str = CONNECTOR
    # ADR 126 E: the stored role and state, the OAuth callback and the confirmation.
    # Fail-closed defaults, as the columns of access.session: no role, pending.
    role: str | None = None
    state: str = "pending"
    callback: str | None = None
    confirmed_at: datetime | None = None
    confirmed_by: str | None = None
    pairing_hash: str | None = field(default=None, repr=False)
    pairing_failures: int = 0

    @property
    def platform(self) -> str | None:
        return callback_platform(self.callback)

    def active(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(UTC)
        return self.revoked_at is None and self.expires_at > now


@dataclass(slots=True)
class EntraUser:
    """A user who signed in with Entra ID (ADR 097 B); the role is xomtra's own."""

    principal: str
    name: str
    username: str | None
    role: str | None
    is_active: bool = True
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    changed_at: datetime | None = None
    changed_by: str | None = None


@dataclass(slots=True)
class SessionAccess:
    """A session with the HA user's state as recorded at the last sign-in."""

    session: SessionInfo
    is_admin: bool
    role: str | None
    # False once HA's user directory no longer lists the user as active (ADR 098).
    is_active: bool = True
    # ADR 126 C: access.effective_role of the session (None: no access, only whoami).
    effective_role: str | None = None


class AccessStore(Protocol):
    # MCP server
    def ha_user_seen_connector(self, ha_user_id: str, name: str, is_admin: bool) -> str | None:
        """Records a sign-in to the connector: a new user with HA's admin flag; an existing
        user keeps their activity and their admin flag can only go down."""
        ...

    def entra_user_seen_connector(
        self, user: str, name: str | None, username: str | None
    ) -> str | None:
        """Records an Entra user of the connector (a new one without role); their role."""
        ...

    def session_touch(
        self,
        session_id: str,
        idp: str,
        subject: str,
        name: str | None,
        days: int,
        *,
        callback: str | None = None,
        pairing: str | None = None,
    ) -> SessionInfo:
        """Records a connector sign-in: new ones pending, without a role (ADR 126 C),
        with the callback of the sign-in and the hash of its pairing code."""
        ...

    def session_check(self, session_id: str) -> SessionAccess | None: ...

    def pending_expire(self) -> int:
        """Revokes every connector pending longer than an hour and drops the pairing hash
        of every revoked connector (ADR 126 E, migration 0015); the number revoked now."""
        ...

    # admin GUI
    def ha_user_seen(self, ha_user_id: str, name: str, is_admin: bool) -> str | None: ...

    def ha_users(self) -> list[HAUserAccess]: ...

    def set_ha_user_role(
        self, ha_user_id: str, role: str | None, changed_by: str | None
    ) -> bool: ...

    def sessions(self, owner: str | None = None) -> list[SessionInfo]:
        """Connector sessions, newest first: all (at most 500), or every one of ``owner``
        (a principal), looked up by the owner, not filtered from the newest."""
        ...

    def revoke_session(self, session_id: str, revoked_by: str | None) -> bool: ...

    def confirm_session(
        self, session_id: str, code: str, role: str, changed_by: str | None, by: str | None
    ) -> str:
        """access.session_confirm: 'ok', 'unknown', 'not_allowed', 'not_pending',
        'expired', 'wrong_code', 'revoked', 'platform' or 'unknown_role'."""
        ...

    def ha_directory_sync(self, users: list[DirectoryEntry]) -> int: ...

    def ha_directory_deadlines(self, enabled: bool) -> bool: ...

    def ha_directory_listed_at(self) -> datetime | None: ...

    # allowed platforms (ADR 126 O14)
    def platforms(self) -> list[Platform]: ...

    def set_platform(self, host: str, enabled: bool, changed_by: str | None) -> bool:
        """False: not a host name."""
        ...

    def remove_platform(self, host: str) -> str:
        """'ok', 'unknown' or 'fixed' (local apps can only be switched off)."""
        ...

    # users of xomtra (ADR 097 B)
    def entra_user_seen(
        self, user: str, name: str | None, username: str | None, app_role: str | None
    ) -> str | None: ...

    def entra_users(self) -> list[EntraUser]: ...

    def set_entra_user_role(
        self, user: str, role: str | None, changed_by: str | None, by: str | None = None
    ) -> bool:
        """``by``: the principal of the admin who changes it, checked under the lock, or
        :data:`SETUP_CODE` (only to make an admin); None is refused."""
        ...

    def principal_role(self, user: str) -> str | None: ...

    # sessions of the admin GUI (ADR 098 N5)
    def admin_session_start(
        self, session_id: str, idp: str, subject: str, name: str | None, hours: int
    ) -> SessionInfo: ...

    def admin_session(self, session_id: str) -> SessionInfo | None: ...

    def revoke_user_sessions(self, subject: str, revoked_by: str | None) -> int: ...


@dataclass(frozen=True, slots=True)
class DirectoryEntry:
    """One user of HA's user directory (``config/auth/list``)."""

    id: str
    is_active: bool
    is_admin: bool


@dataclass
class MemoryAccessStore:
    """In-memory store (tests, local development)."""

    users: dict[str, HAUserAccess] = field(default_factory=dict)
    rows: dict[str, SessionInfo] = field(default_factory=dict)
    entra: dict[str, EntraUser] = field(default_factory=dict)
    # access.ha_directory.listed_at: starts with the store, like at the upgrade.
    directory_listed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    directory_deadlines: bool = True
    platform: dict[str, Platform] = field(
        default_factory=lambda: {h: Platform(h, on) for h, on in DEFAULT_PLATFORMS}
    )
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def ha_user_seen(self, ha_user_id: str, name: str, is_admin: bool) -> str | None:
        now = datetime.now(UTC)
        with self._lock:
            user = self.users.get(ha_user_id)
            if user is None:
                user = HAUserAccess(ha_user_id, name, None, now)
                self.users[ha_user_id] = user
            user.name, user.last_seen_at, user.is_admin = name, now, is_admin
            user.is_active = True
            return user.role

    def ha_user_seen_connector(self, ha_user_id: str, name: str, is_admin: bool) -> str | None:
        now = datetime.now(UTC)
        with self._lock:
            user = self.users.get(ha_user_id)
            if user is None:
                user = HAUserAccess(ha_user_id, name, None, now)
                user.is_admin = is_admin
                self.users[ha_user_id] = user
            user.name, user.last_seen_at = name, now
            user.is_admin = user.is_admin and is_admin
            return user.role if user.is_active else None

    def session_touch(
        self,
        session_id: str,
        idp: str,
        subject: str,
        name: str | None,
        days: int,
        *,
        callback: str | None = None,
        pairing: str | None = None,
    ) -> SessionInfo:
        now = datetime.now(UTC)
        with self._lock:
            row = self.rows.get(session_id)
            if row is None:
                if callback is not None and (why := _new_connector_refused(callback, pairing)):
                    raise AccessStoreError(why)
                # As access.session_touch (0013): pending, without a role.
                row = SessionInfo(
                    session_id,
                    idp,
                    subject,
                    name,
                    now,
                    now + timedelta(days=min(max(days, 1), 365)),
                    role=None,
                    state="pending",
                    callback=callback,
                    pairing_hash=pairing,
                )
                self.rows[session_id] = row
            row.last_used_at = now
            return self._effective(row)

    def _effective(self, row: SessionInfo) -> SessionInfo:
        user = self.users.get(row.subject)
        listed = user.directory_at if user else None
        return replace(
            row, expires_at=session_ends(row.idp, row.created_at, row.expires_at, listed)
        )

    def pending_expire(self) -> int:
        now = datetime.now(UTC)
        ended = 0
        with self._lock:
            for row in self.rows.values():
                if row.kind != CONNECTOR:
                    continue
                if (
                    row.state == "pending"
                    and row.revoked_at is None
                    and row.created_at < now - PENDING_HOURS
                ):
                    row.revoked_at, row.revoked_by = now, "pending expired"
                    ended += 1
                if row.revoked_at is not None:
                    row.pairing_hash = None
        return ended

    def session_check(self, session_id: str) -> SessionAccess | None:
        with self._lock:
            row = self.rows.get(session_id)
            if row is None or row.kind != CONNECTOR:
                return None
            row.last_used_at = datetime.now(UTC)
            user = self.users.get(row.subject)
            return SessionAccess(
                self._effective(row),
                bool(user and user.is_admin),
                user.role if user else None,
                user.is_active if user else True,
                self._effective_role(row),
            )

    def _effective_role(self, row: SessionInfo) -> str | None:
        """access.effective_role (ADR 126 C): none while pending or without a stored
        role; an admin's access keeps its stored role, anyone else's has the owner's."""
        who = f"{row.idp}:{row.subject}"
        owner = self.owner_role(who)
        if owner is None or row.state != "confirmed" or row.role is None:
            return None
        if owner == ADMIN:
            return row.role
        if owner == READER and self._role_of(who) == ADMIN:  # an Admin, old directory
            return READER if row.role == ADMIN else row.role
        return owner

    def owner_role(self, user: str) -> str | None:
        """access.owner_role in memory: principal_role with the deadlines of HA's user
        directory (ADR 126 O13); e.g. MemoryTokenStore.role_of."""
        role = self._role_of(user)
        if role is None or not user.startswith("ha:") or not self.directory_deadlines:
            return role
        age = datetime.now(UTC) - self.directory_listed_at
        if age >= DIRECTORY_USER_DAYS:
            return None
        return READER if role == ADMIN and age >= DIRECTORY_ADMIN_DAYS else role

    def ha_directory_listed_at(self) -> datetime | None:
        return self.directory_listed_at

    def platforms(self) -> list[Platform]:
        with self._lock:
            return sorted((replace(p) for p in self.platform.values()), key=lambda p: p.host)

    def set_platform(self, host: str, enabled: bool, changed_by: str | None) -> bool:
        if host_name(host) != host:
            return False
        with self._lock:
            self.platform[host] = Platform(host, enabled, datetime.now(UTC), changed_by)
        return True

    def remove_platform(self, host: str) -> str:
        if host == LOOPBACK:
            return "fixed"
        with self._lock:
            return "ok" if self.platform.pop(host, None) is not None else "unknown"

    def ha_directory_deadlines(self, enabled: bool) -> bool:
        changed = self.directory_deadlines != enabled
        self.directory_deadlines = enabled
        return changed

    def ha_users(self) -> list[HAUserAccess]:
        return sorted((replace(u) for u in self.users.values()), key=lambda u: u.name.casefold())

    def set_ha_user_role(self, ha_user_id: str, role: str | None, changed_by: str | None) -> bool:
        user = self.users.get(ha_user_id)
        if user is None:
            return False
        user.role, user.changed_at, user.changed_by = role, datetime.now(UTC), changed_by
        return True

    def sessions(self, owner: str | None = None) -> list[SessionInfo]:
        return sorted(
            (
                self._effective(r)
                for r in self.rows.values()
                if r.kind == CONNECTOR and (owner is None or principal(r.idp, r.subject) == owner)
            ),
            key=lambda r: r.created_at,
            reverse=True,
        )

    def revoke_session(self, session_id: str, revoked_by: str | None) -> bool:
        row = self.rows.get(session_id)
        if row is None or row.revoked_at is not None:
            return False
        row.revoked_at, row.revoked_by = datetime.now(UTC), revoked_by
        return True

    def confirm_session(  # noqa: PLR0911 - one return per check, as access.session_confirm
        self, session_id: str, code: str, role: str, changed_by: str | None, by: str | None
    ) -> str:
        now = datetime.now(UTC)
        with self._lock:
            row = self.rows.get(session_id)
            if row is None or row.kind != CONNECTOR or row.revoked_at is not None:
                return "unknown"
            caller = self.owner_role(by) if by else None
            if caller is None or (by != f"{row.idp}:{row.subject}" and caller != ADMIN):
                return "not_allowed"
            if row.state != "pending":
                return "not_pending"
            if row.created_at < now - PENDING_HOURS:
                return "expired"
            if not PAIRING_CODE.fullmatch(code or "") or row.pairing_hash != pairing_hash(
                session_id, code
            ):
                row.pairing_failures += 1
                if row.pairing_failures >= 5:
                    row.revoked_at, row.revoked_by = now, "pairing code"
                    return "revoked"
                return "wrong_code"
            allowed = self.platform.get(row.platform or "")
            if allowed is None or not allowed.enabled:
                return "platform"
            if role not in (ADMIN, READER):
                return "unknown_role"
            owners = self.owner_role(f"{row.idp}:{row.subject}")
            if owners is None or owners not in (ADMIN, role):
                return "not_allowed"
            row.state, row.role, row.pairing_hash = "confirmed", role, None
            row.confirmed_at, row.confirmed_by = now, changed_by
            return "ok"

    def ha_directory_sync(self, users: list[DirectoryEntry]) -> int:
        if not users:  # HA always lists its owner: an empty listing is no listing
            return 0
        listed = {u.id: u for u in users}
        now = datetime.now(UTC)
        with self._lock:
            self.directory_listed_at = now
            for user in self.users.values():
                entry = listed.get(user.ha_user_id)
                user.is_active = entry is not None and entry.is_active
                if entry is not None:
                    user.is_admin = entry.is_admin
                user.directory_at = now
            return len(self.users)

    def entra_user_seen(
        self, user: str, name: str | None, username: str | None, app_role: str | None
    ) -> str | None:
        now = datetime.now(UTC)
        with self._lock:
            row = self.entra.get(user)
            if row is None:  # ADR 126 A2: no first role from the app roles
                row = EntraUser(user, name or "", username, None, True, now)
                self.entra[user] = row
            row.name, row.username, row.last_seen_at = name or "", username, now
            return row.role if row.is_active else None

    def entra_user_seen_connector(
        self, user: str, name: str | None, username: str | None
    ) -> str | None:
        now = datetime.now(UTC)
        with self._lock:
            row = self.entra.get(user)
            if row is None:
                row = EntraUser(user, name or "", username, None, True, now)
                self.entra[user] = row
            row.name, row.username, row.last_seen_at = name or "", username, now
            return row.role if row.is_active else None

    def entra_users(self) -> list[EntraUser]:
        return sorted((replace(u) for u in self.entra.values()), key=lambda u: u.name.casefold())

    def set_entra_user_role(
        self, user: str, role: str | None, changed_by: str | None, by: str | None = None
    ) -> bool:
        """Raises :class:`LastAdminError` instead of removing the last active admin."""
        with self._lock:
            if by == SETUP_CODE:
                if role != ADMIN:
                    raise RoleChangeRefused("not_admin")
            elif by is None or self._role_of(by) != ADMIN:
                raise RoleChangeRefused("not_admin")
            row = self.entra.get(user)
            if row is None:
                return False
            others = any(
                u.role == ADMIN and u.is_active and u.principal != user for u in self.entra.values()
            )
            if row.role == ADMIN and row.is_active and role != ADMIN and not others:
                raise LastAdminError(user)
            if role is not None and role not in ROLES:
                raise RoleChangeRefused("unknown_role")
            row.role, row.changed_at, row.changed_by = role, datetime.now(UTC), changed_by
            return True

    def principal_role(self, user: str) -> str | None:
        return self._role_of(user)

    def _role_of(self, user: str) -> str | None:
        if user.startswith("ha:"):
            ha = self.users.get(user[3:])
            if ha is None or not ha.is_active:
                return None
            return ADMIN if ha.is_admin else ha.role
        if user.startswith("entra:"):
            row = self.entra.get(user)
            return row.role if row is not None and row.is_active else None
        return None

    def admin_session_start(
        self, session_id: str, idp: str, subject: str, name: str | None, hours: int
    ) -> SessionInfo:
        now = datetime.now(UTC)
        row = SessionInfo(
            session_id, idp, subject, name, now, now + timedelta(hours=hours), now, kind=ADMIN_GUI
        )
        with self._lock:
            self.rows[session_id] = row
        return replace(row)

    def admin_session(self, session_id: str) -> SessionInfo | None:
        with self._lock:
            row = self.rows.get(session_id)
            if row is None or row.kind != ADMIN_GUI:
                return None
            row.last_used_at = datetime.now(UTC)
            return replace(row)

    def revoke_user_sessions(self, subject: str, revoked_by: str | None) -> int:
        now, done = datetime.now(UTC), 0
        with self._lock:
            for row in self.rows.values():
                if row.subject == subject and row.revoked_at is None:
                    row.revoked_at, row.revoked_by = now, revoked_by
                    done += 1
        return done


SESSION_COLUMNS = (
    "id, idp, subject, name, created_at, expires_at, last_used_at, revoked_at, revoked_by"
)
ENTRA_COLUMNS = (
    "principal, name, username, role, is_active, first_seen_at, last_seen_at, changed_at, "
    "changed_by"
)
USER_COLUMNS = (
    "ha_user_id, name, role, first_seen_at, last_seen_at, changed_at, changed_by, is_admin, "
    "is_active, directory_at"
)


class PostgresAccessStore:
    """Schema ``access`` of the audit database (psycopg2, one connection, serialised)."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._conn: Any = None
        self._lock = threading.Lock()

    def _run(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        import psycopg2  # noqa: PLC0415 - only needed with the database store

        with self._lock:
            for attempt in (1, 2):
                try:
                    if self._conn is None or self._conn.closed:
                        self._conn = psycopg2.connect(self._dsn, connect_timeout=5)
                        self._conn.autocommit = True
                    with self._conn.cursor() as cur:
                        cur.execute(sql, params)
                        return list(cur.fetchall()) if cur.description else []
                except psycopg2.OperationalError as err:
                    self._conn = None
                    if attempt == 2:
                        raise AccessStoreError("Access store unavailable") from err
                except psycopg2.Error as err:
                    raise AccessStoreError("Access store error") from err
        return []  # pragma: no cover - loop always returns or raises

    def ha_user_seen(self, ha_user_id: str, name: str, is_admin: bool) -> str | None:
        rows = self._run("SELECT access.ha_user_seen(%s, %s, %s)", (ha_user_id, name, is_admin))
        return rows[0][0] if rows else None

    def ha_user_seen_connector(self, ha_user_id: str, name: str, is_admin: bool) -> str | None:
        rows = self._run(
            "SELECT access.ha_user_seen_connector(%s, %s, %s)", (ha_user_id, name, is_admin)
        )
        return rows[0][0] if rows else None

    def entra_user_seen_connector(
        self, user: str, name: str | None, username: str | None
    ) -> str | None:
        rows = self._run(
            "SELECT access.entra_user_seen_connector(%s, %s, %s)", (user, name, username)
        )
        return rows[0][0] if rows else None

    def session_touch(
        self,
        session_id: str,
        idp: str,
        subject: str,
        name: str | None,
        days: int,
        *,
        callback: str | None = None,
        pairing: str | None = None,
    ) -> SessionInfo:
        rows = (
            self._run(
                f"SELECT {SESSION_COLUMNS} FROM access.session_touch(%s, %s, %s, %s, %s)",
                (session_id, idp, subject, name, days),
            )
            if callback is None
            else self._run(
                f"SELECT {SESSION_COLUMNS} FROM access.session_touch(%s, %s, %s, %s, %s, %s, %s)",
                (session_id, idp, subject, name, days, callback, pairing),
            )
        )
        if not rows:
            raise AccessStoreError("Session not recorded")
        return SessionInfo(*rows[0])

    def pending_expire(self) -> int:
        rows = self._run("SELECT access.pending_expire()", ())
        return int(rows[0][0]) if rows else 0

    def session_check(self, session_id: str) -> SessionAccess | None:
        rows = self._run(
            f"SELECT {SESSION_COLUMNS}, is_admin, role, is_active, effective_role, state"
            " FROM access.connector_access(%s)",
            (session_id,),
        )
        if not rows:
            return None
        *session, is_admin, role, is_active, effective, state = rows[0]
        return SessionAccess(
            replace(SessionInfo(*session), state=state),
            bool(is_admin),
            role,
            is_active is not False,
            effective,
        )

    def ha_users(self) -> list[HAUserAccess]:
        rows = self._run(f"SELECT {USER_COLUMNS} FROM access.ha_user ORDER BY lower(name)", ())
        return [HAUserAccess(*r) for r in rows]

    def set_ha_user_role(self, ha_user_id: str, role: str | None, changed_by: str | None) -> bool:
        rows = self._run(
            "UPDATE access.ha_user SET role = %s, changed_at = now(), changed_by = %s "
            "WHERE ha_user_id = %s RETURNING ha_user_id",
            (role, changed_by, ha_user_id),
        )
        return bool(rows)

    def sessions(self, owner: str | None = None) -> list[SessionInfo]:
        # expires_at as the MCP server applies it (ADR 098 O1); columns in the order of
        # SESSION_COLUMNS, which SessionInfo(*r) relies on.
        select = (
            "SELECT s.id, s.idp, s.subject, s.name, s.created_at, "
            "access.session_ends(s.idp, s.created_at, s.expires_at, u.directory_at), "
            "s.last_used_at, s.revoked_at, s.revoked_by, s.kind, s.role, s.state, "
            "s.callback, s.confirmed_at, s.confirmed_by FROM access.session s "
            "LEFT JOIN access.ha_user u ON u.ha_user_id = s.subject WHERE s.kind = %s "
        )
        if owner is None:
            rows = self._run(select + "ORDER BY s.created_at DESC LIMIT 500", (CONNECTOR,))
        else:
            # Every connector of the owner, not only those among the newest (N-047);
            # the reverse of principal().
            idp, _, subject = owner.partition(":")
            idps = {"ha": ("ha", "ha-ingress"), "entra": ("entra",)}.get(idp)
            if idps is None or not subject:
                return []
            rows = self._run(
                select + "AND s.idp = ANY(%s) AND s.subject = %s ORDER BY s.created_at DESC",
                (CONNECTOR, list(idps), subject),
            )
        return [SessionInfo(*r) for r in rows]

    def confirm_session(
        self, session_id: str, code: str, role: str, changed_by: str | None, by: str | None
    ) -> str:
        rows = self._run(
            "SELECT access.session_confirm(%s, %s, %s, %s, %s)",
            (session_id, code, role, changed_by, by),
        )
        return str(rows[0][0]) if rows else "unknown"

    def revoke_session(self, session_id: str, revoked_by: str | None) -> bool:
        rows = self._run(
            "UPDATE access.session SET revoked_at = now(), revoked_by = %s "
            "WHERE id = %s AND revoked_at IS NULL RETURNING id",
            (revoked_by, session_id),
        )
        return bool(rows)

    def ha_directory_sync(self, users: list[DirectoryEntry]) -> int:
        if not users:
            return 0
        payload = json.dumps(
            [{"id": u.id, "is_active": u.is_active, "is_admin": u.is_admin} for u in users]
        )
        rows = self._run("SELECT access.ha_directory_sync(%s::jsonb)", (payload,))
        return int(rows[0][0]) if rows else 0

    def ha_directory_listed_at(self) -> datetime | None:
        rows = self._run("SELECT listed_at FROM access.ha_directory", ())
        return rows[0][0] if rows else None

    def platforms(self) -> list[Platform]:
        rows = self._run(
            "SELECT host, enabled, changed_at, changed_by FROM access.platform ORDER BY host", ()
        )
        return [Platform(*r) for r in rows]

    def set_platform(self, host: str, enabled: bool, changed_by: str | None) -> bool:
        rows = self._run("SELECT access.set_platform(%s, %s, %s)", (host, enabled, changed_by))
        return bool(rows) and rows[0][0] == "ok"

    def remove_platform(self, host: str) -> str:
        rows = self._run("SELECT access.remove_platform(%s)", (host,))
        return str(rows[0][0]) if rows else "unknown"

    def ha_directory_deadlines(self, enabled: bool) -> bool:
        rows = self._run("SELECT access.ha_directory_deadlines(%s)", (enabled,))
        return bool(rows and rows[0][0])

    def entra_user_seen(
        self, user: str, name: str | None, username: str | None, app_role: str | None
    ) -> str | None:
        rows = self._run(
            "SELECT access.entra_user_seen(%s, %s, %s, %s)", (user, name, username, app_role)
        )
        return rows[0][0] if rows else None

    def entra_users(self) -> list[EntraUser]:
        rows = self._run(f"SELECT {ENTRA_COLUMNS} FROM access.entra_user ORDER BY lower(name)", ())
        return [EntraUser(*r) for r in rows]

    def set_entra_user_role(
        self, user: str, role: str | None, changed_by: str | None, by: str | None = None
    ) -> bool:
        rows = self._run(
            "SELECT access.set_entra_user_role(%s, %s, %s, %s)", (user, role, changed_by, by)
        )
        result = rows[0][0] if rows else None
        if result == "last_admin":
            raise LastAdminError(user)
        if result in {"not_admin", "unknown_role"}:
            raise RoleChangeRefused(result)
        return result == "ok"

    def principal_role(self, user: str) -> str | None:
        rows = self._run("SELECT access.principal_role(%s)", (user,))
        return rows[0][0] if rows else None

    def admin_session_start(
        self, session_id: str, idp: str, subject: str, name: str | None, hours: int
    ) -> SessionInfo:
        rows = self._run(
            "INSERT INTO access.session (id, idp, subject, name, expires_at, last_used_at, kind) "
            "VALUES (%s, %s, %s, %s, now() + make_interval(hours => %s), now(), %s) "
            f"RETURNING {SESSION_COLUMNS}",
            (session_id, idp, subject, (name or "")[:200], hours, ADMIN_GUI),
        )
        if not rows:
            raise AccessStoreError("Session not recorded")
        return replace(SessionInfo(*rows[0]), kind=ADMIN_GUI)

    def admin_session(self, session_id: str) -> SessionInfo | None:
        rows = self._run(
            "UPDATE access.session SET last_used_at = now() "
            "WHERE id = %s AND kind = %s "
            f"RETURNING {SESSION_COLUMNS}",
            (session_id, ADMIN_GUI),
        )
        return replace(SessionInfo(*rows[0]), kind=ADMIN_GUI) if rows else None

    def revoke_user_sessions(self, subject: str, revoked_by: str | None) -> int:
        rows = self._run(
            "UPDATE access.session SET revoked_at = now(), revoked_by = %s "
            "WHERE subject = %s AND revoked_at IS NULL RETURNING id",
            (revoked_by, subject),
        )
        return len(rows)


class EntraRoles:
    """The role xomtra gives an Entra user (ADR 097 B1), cached for ``ttl`` seconds.

    Entra's app roles give no role (ADR 126 O12, audit migration 0010): a user first
    seen here waits without a role until an admin gives one on the page Users. Without
    the database the caller gets no role (fail closed)."""

    def __init__(self, store: AccessStore, ttl: float = 30.0) -> None:
        self.store = store
        self.ttl = ttl
        self._cache: dict[str, tuple[float, tuple[str, ...]]] = {}

    async def __call__(self, ident: Any) -> tuple[str, ...]:
        import asyncio  # noqa: PLC0415 - keeps this module free of asyncio at import
        import time  # noqa: PLC0415

        who = ident.principal
        if not who:
            return ()
        now = time.monotonic()
        cached = self._cache.get(who)
        if cached and cached[0] > now:
            return cached[1]
        try:
            role = await asyncio.to_thread(
                self.store.entra_user_seen_connector, who, ident.name, ident.username
            )
        except AccessStoreError:
            return ()
        roles = (role,) if role else ()
        if len(self._cache) > 1000:
            self._cache.clear()
        self._cache[who] = (now + self.ttl, roles)
        return roles


def expiry_warning(expires_at: datetime, now: datetime | None = None) -> str | None:
    """Text for the assistant when the connector's sign-in ends soon (ADR 081)."""
    now = now or datetime.now(UTC)
    left = expires_at - now
    if left > timedelta(days=WARN_DAYS):
        return None
    return (
        f"The sign-in of this Claude connector to xomtra ends on {expires_at.date().isoformat()}"
        " (UTC). Tell the user once, briefly: after that date they reconnect the connector "
        "in Claude's settings and sign in to Home Assistant again, from a network where "
        "their browser reaches Home Assistant (at home or over VPN). Nothing is lost."
    )
