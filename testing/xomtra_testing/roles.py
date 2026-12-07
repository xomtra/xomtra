"""Giving Entra users a role in tests (review of #268).

Every role change names the admin who makes it. A fixture makes an admin through the
setup link and gives every other role as an active admin: the user itself first, then
another active Entra admin, then a Home Assistant admin of the memory store.
"""

from __future__ import annotations

from typing import Any

from xomtra_mcp.access import ADMIN, SETUP_CODE


def give_role(store: Any, user: str, role: str | None, changed_by: str | None = "test") -> bool:
    return bool(store.set_entra_user_role(user, role, changed_by, _caller(store, user, role)))


def _caller(store: Any, user: str, role: str | None) -> str | None:
    if role == ADMIN:
        return SETUP_CODE
    admins = sorted(
        (u.principal for u in store.entra_users() if u.role == ADMIN and u.is_active),
        key=lambda p: (p != user, p),
    )
    if admins:
        return str(admins[0])
    for ha_id, ha in sorted(getattr(store, "users", {}).items()):
        if ha.is_admin and ha.is_active:
            return f"ha:{ha_id}"
    return None
