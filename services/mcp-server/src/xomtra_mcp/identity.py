"""Caller identity derived from the validated access token."""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Any

from fastmcp.server.dependencies import get_access_token

from xomtra_mcp.access import principal


@dataclass(frozen=True, slots=True)
class Identity:
    authenticated: bool
    subject: str | None = None
    name: str | None = None
    username: str | None = None
    roles: tuple[str, ...] = ()
    scopes: tuple[str, ...] = field(default_factory=tuple)
    # Who vouched for the identity: entra | ha | token (ADR 040/053/059); dev without auth.
    idp: str | None = None
    # End of the connector's sign-in (Home Assistant sessions, ADR 081), ISO 8601 UTC.
    session_expires_at: str | None = None
    # Entra ID: the tenant of the user (with the object id the user of xomtra, ADR 097 B).
    tenant: str | None = None
    # A pending connector (ADR 126 C): the code its user confirms it with; no roles.
    pairing_code: str | None = None

    @property
    def principal(self) -> str | None:
        """The user of xomtra (``ha:…``, ``entra:<tid>:<oid>``); None for tokens."""
        if self.idp == "entra":
            return principal("entra", f"{self.tenant}:{self.subject}") if self.tenant else None
        return principal(self.idp, self.subject)


def identity_from_claims(claims: dict[str, Any], scopes: list[str]) -> Identity:
    # Upstream claims may be nested under "upstream_claims" (FastMCP-issued JWT) or be
    # the token payload itself. Home Assistant users and personal tokens carry "idp".
    upstream = claims.get("upstream_claims")
    source: dict[str, Any] = upstream if isinstance(upstream, dict) else claims
    if claims.get("idp") == "ha" and claims.get("sid"):
        # A connector of an HA sign-in: its session is checked on every request, so
        # these claims are current; the copy from the sign-in is not (a pending
        # connector gets its role once confirmed, ADR 126 C).
        source = claims
    roles = source.get("roles") or []
    return Identity(
        authenticated=True,
        subject=source.get("oid") or source.get("sub"),
        name=source.get("name"),
        username=source.get("preferred_username") or source.get("upn") or source.get("email"),
        roles=tuple(str(r) for r in roles) if isinstance(roles, list) else (),
        scopes=tuple(scopes),
        # No silent default (ADR 098 N6): Entra's tokens are known by their tenant and
        # object id, before any "idp" claim (Entra sets one of its own for guests and
        # personal accounts; review of #268, N268-1).
        idp=_entra(source) or _text(source.get("idp")) or _text(claims.get("idp")),
        session_expires_at=_text(source.get("session_expires_at")),
        tenant=_text(source.get("tid")),
        pairing_code=_text(source.get("pairing_code")),
    )


def _entra(source: dict[str, Any]) -> str | None:
    return "entra" if _text(source.get("tid")) and _text(source.get("oid")) else None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def current_identity() -> Identity:
    token = get_access_token()
    if token is None:
        return Identity(authenticated=False)
    return identity_from_claims(dict(token.claims or {}), list(token.scopes))


# The caller with the roles xomtra gives them (set by the policy middleware per call).
_resolved: ContextVar[Identity | None] = ContextVar("xomtra_identity", default=None)


def set_caller(ident: Identity) -> Token[Identity | None]:
    return _resolved.set(ident)


def reset_caller(token: Token[Identity | None]) -> None:
    _resolved.reset(token)


def caller() -> Identity:
    """The caller as the policy sees them (Entra roles from xomtra's database)."""
    return _resolved.get() or current_identity()
