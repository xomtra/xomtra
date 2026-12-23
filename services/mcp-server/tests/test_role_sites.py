"""Where the MCP server gives a caller roles (ADR 126, 127): each place gives at most one.

A new or changed place fails here. Check that it cannot give two roles, then pin it.
"""

import re
from collections import Counter
from pathlib import Path

import pytest

import xomtra_mcp
from xomtra_mcp.access import EntraRoles
from xomtra_mcp.ha_auth import HAUser, RoleMap, roles_for
from xomtra_mcp.identity import Identity

SITE = re.compile(
    r"[\"']roles[\"'](:|\] ?\+?=[^=]|, )"
    r"|(^|[^_a-z])roles(: [^=]+)? ?\+?=[^=]"
    r"|(^|[^_a-z])roles\.(append|extend|insert)\("
)

#: (file, line of code) -> how often. Left out: policy.py reads the roles, and
#: admin/ gives them only to a session of the admin GUI, never to a caller of the MCP server.
SITES = {
    ("access.py", "roles = (role,) if role else ()"): 1,
    ("audit.py", "roles: list[str] = field(default_factory=list)"): 1,
    ("guard.py", "ident = replace(ident, roles=())"): 1,
    ("guard.py", "ident = replace(ident, roles=roles)"): 1,
    ("guard.py", "record.roles = list(ident.roles)"): 1,
    ("guard.py", "replace(ident, roles=(READER,)), KNOWN_VIEWS"): 1,
    ("guard.py", "return ident, Access(roles=ident.roles, known_views=KNOWN_VIEWS)"): 1,
    ("guard.py", "roles=list(ident.roles) if ident.idp in TRUSTED_ROLE_IDPS else [],"): 1,
    (
        "guard.py",
        "roles = await self.entra_roles(ident) if self.entra_roles is not None else ()",
    ): 1,
    ("ha_auth.py", '"roles": [],'): 1,
    ("ha_auth.py", '"roles": roles,'): 1,
    ("ha_auth.py", "roles = [state.effective_role] if allowed and state.effective_role else []"): 1,
    ("ha_auth.py", "roles = roles_for(user, self.role_map, self.allowed_users, listed)"): 1,
    ("ha_auth.py", 'roles=list((claims or {}).get("roles") or []),'): 1,
    ("identity.py", "roles: tuple[str, ...] = ()"): 1,
    ("identity.py", 'roles = source.get("roles") or []'): 1,
    ("identity.py", "roles=tuple(str(r) for r in roles) if isinstance(roles, list) else (),"): 1,
    ("server.py", '"roles": list(ident.roles),'): 1,
    (
        "server.py",
        'authenticated=True, subject="dev", roles=tuple(settings.dev_roles), idp="dev"',
    ): 1,
    ("tokens.py", '"roles": [role] if role else [],'): 1,
}


def test_role_composition_sites_pinned() -> None:
    root = Path(xomtra_mcp.__file__).parent
    found = Counter(
        (path.relative_to(root).as_posix(), line.strip())
        for path in root.rglob("*.py")
        if path.name != "policy.py" and path.relative_to(root).parts[0] != "admin"
        for line in path.read_text("utf-8").splitlines()
        if SITE.search(line)
    )
    assert dict(found) == SITES


@pytest.mark.parametrize(
    "line",
    [
        "roles = [a]",
        "roles += [a]",
        "roles: tuple[str, ...] = (a, b)",
        "roles.append(a)",
        "roles.extend(more)",
        "Identity(roles=(a, b))",
        '{"roles": [a, b]}',
        'claims["roles"] = [a, b]',
        "{'roles': [a, b]}",
        "self.roles = (a, b)",
        "ident.roles += (b,)",
        'setattr(ident, "roles", (a, b))',
    ],
)
def test_the_pin_sees_every_way_to_give_roles(line: str) -> None:
    assert SITE.search(line)


@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.parametrize("listed", [None, "xomtra.Reader"])
def test_a_home_assistant_user_gets_at_most_one_role(admin: bool, listed: str | None) -> None:
    user = HAUser("u1", "Test", is_owner=admin, is_admin=admin)
    assert len(roles_for(user, RoleMap(), None, listed)) <= 1


async def test_an_entra_user_gets_one_role_whatever_the_token_says() -> None:
    class Store:
        def entra_user_seen_connector(self, *_a: object) -> str:
            return "xomtra.Reader"

    ident = Identity(
        authenticated=True, subject="o", tenant="t", idp="entra", roles=("xomtra.Admin", "Other")
    )
    assert await EntraRoles(Store())(ident) == ("xomtra.Reader",)  # type: ignore[arg-type]
