"""Independent negative tests of #379, part 2: roles are never merged (ADR 126, 127).

Written by another session than the code (ADR 104). The question of every test: does an
identity with more than one role ever get more than ``whoami``, whatever the roles, their
order, where they come from, and what the admin page has stored for them?
"""

import itertools
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.data import KNOWN_VIEWS
from xomtra_mcp.guard import NO_ROLE_INSTRUCTIONS, PolicyMiddleware
from xomtra_mcp.identity import Identity, identity_from_claims
from xomtra_mcp.policy import Access, Policy
from xomtra_mcp.reader_filter import CachedReaderFilter, ReaderFilter
from xomtra_mcp.server import create_server

READER, ADMIN = "xomtra.Reader", "xomtra.Admin"
GRANTS: dict[str, dict[str, Any]] = {
    "hides": {
        "tools": ["query_sql"],
        "views": ["states", "entities"],
        "deny_entities": ["person.*"],
        "hide_columns": {"states": ["attributes"]},
        "max_rows": 10,
    },
    "other_view": {"tools": ["query_sql"], "views": ["entities"], "max_rows": 100_000},
    "same_deny": {"tools": ["query_sql"], "views": ["entities"], "deny_entities": ["person.*"]},
    "all": {"tools": ["*"], "views": ["*"]},
    "empty": {},
}
POLICY = Policy.parse({"roles": GRANTS})

# More than one role, as a sign-in or a setting might write it.
SEVERAL = [
    (READER, ADMIN),
    (ADMIN, READER),
    (ADMIN, ADMIN, READER),
    (ADMIN, "Unknown"),
    (ADMIN, ""),
    (ADMIN, f" {ADMIN}"),
    (ADMIN, ADMIN.lower()),
    (ADMIN.lower(), ADMIN),
    (READER, "*"),
]


def assert_nothing(access: Access) -> None:
    assert access.tools == {"whoami"}
    assert (access.views, access.allowed_views, access.max_rows) == (frozenset(), [], 0)
    assert access.allow_entities == ()
    assert not any(access.can_view(v) for v in KNOWN_VIEWS)


def test_no_combination_of_grants_gives_anything() -> None:
    for size in range(2, len(GRANTS) + 1):
        for roles in itertools.permutations(GRANTS, size):
            assert_nothing(POLICY.access_for(Identity(True, roles=roles, idp="ha"), KNOWN_VIEWS))


@pytest.mark.parametrize("roles", SEVERAL)
def test_no_spelling_of_a_second_role_is_ignored(roles: tuple[str, ...]) -> None:
    assert_nothing(Policy.load().access_for(Identity(True, roles=roles, idp="ha"), KNOWN_VIEWS))


@pytest.mark.parametrize("name", list(GRANTS))
def test_one_role_keeps_every_limit_of_its_own(name: str) -> None:
    """Also when it is listed twice: the same role is one role."""
    grant = POLICY.roles[name]
    for roles in ((name,), (name, name)):
        access = POLICY.access_for(Identity(True, roles=roles, idp="ha"), KNOWN_VIEWS)
        assert access.tools == grant.tools | {"whoami"}
        assert (access.views, access.max_rows) == (grant.views, grant.max_rows)
        assert set(access.deny_entities) == grant.deny_entities
        assert access.hidden_columns == grant.hide_columns
    nobody = Identity(False, roles=(name,), idp="ha")
    assert_nothing(POLICY.access_for(nobody, KNOWN_VIEWS))


# Every source of a role the middleware trusts, here with a fault that gives two.
def _claims(**claims: Any) -> Identity:
    return identity_from_claims({"sub": "u1", "roles": [READER, ADMIN], **claims}, [])


SOURCES = {
    "personal token": _claims(idp="token"),
    "home assistant": _claims(idp="ha", sid="s1"),
    "development": Identity(True, subject="dev", roles=(READER, ADMIN), idp="dev"),
    "entra directory": Identity(True, subject="o1", tenant="t1", idp="entra"),
    "two and a pairing code": _claims(idp="ha", sid="s1", pairing_code="AAAA-BBBB"),
}


async def _directory(_: Identity) -> tuple[str, ...]:
    return (READER, ADMIN)


def _down() -> Any:
    raise RuntimeError("store down")


OPEN = ReaderFilter(deny=(), allow=("person.x",), hide_attributes=False, views=None, max_rows=None)
SETTINGS = {
    "none stored": lambda: {},
    "stored for both": lambda: {READER: OPEN, ADMIN: OPEN},
    "never loaded": _down,
}


@pytest.mark.parametrize("settings", list(SETTINGS))
@pytest.mark.parametrize("source", list(SOURCES))
async def test_two_roles_from_any_source_are_refused_and_audited(
    source: str, settings: str
) -> None:
    audit = MemoryAuditSink()
    middleware = PolicyMiddleware(
        Policy.load(),
        audit,
        lambda: SOURCES[source],
        CachedReaderFilter(SETTINGS[settings]),
        _directory,
    )
    names = ["whoami", "server_info", "list_views", "query_sql", "get_brief", "ha_overview"]

    async def tools(_: Any) -> Any:  # what the server has
        return [SimpleNamespace(name=n) for n in names]

    async def ran(_: Any) -> Any:
        raise AssertionError("the tool ran")

    never: Any = ran

    context: Any = SimpleNamespace(message=None)
    listed: Any = tools
    assert [t.name for t in await middleware.on_list_tools(context, listed)] == ["whoami"]
    for name in names[1:]:
        call: Any = SimpleNamespace(message=SimpleNamespace(name=name, arguments={"n": name}))
        with pytest.raises(ToolError, match="Access denied"):
            await middleware.on_call_tool(call, never)
    assert [(r.tool, r.decision, r.outcome) for r in audit.records] == [
        (n, "denied", "denied") for n in names[1:]
    ]
    assert all(r.roles == [READER, ADMIN] for r in audit.records)  # the fault can be found


@pytest.mark.parametrize("roles", [[READER, ADMIN], [ADMIN, "Unknown"]])
async def test_two_roles_reach_no_data_through_the_server(roles: list[str]) -> None:
    class Untouched:  # stands for the lake
        def __getattr__(self, name: str) -> Any:
            if name.startswith("_"):
                raise AttributeError(name)
            return lambda *_a, **_k: pytest.fail(f"{name} read the lake")

    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=roles)  # type: ignore[arg-type]
    app = create_server(settings, data=Untouched(), audit=MemoryAuditSink())
    async with Client(app) as client:
        assert [t.name for t in await client.list_tools()] == ["whoami"]
        assert (await client.call_tool("whoami")).data["roles"] == roles
        for name, args in (("query_sql", {"sql": "SELECT 1"}), ("list_views", {})):
            with pytest.raises(ToolError, match="Access denied"):
                await client.call_tool(name, args)


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_two_roles_are_told_that_they_have_no_access(mode: Any) -> None:
    """N379-4: not the instructions of a caller with access, in both protocol eras."""
    settings = Settings(auth_mode="none", host="127.0.0.1", dev_roles=[READER, ADMIN])
    async with Client(create_server(settings, audit=MemoryAuditSink()), mode=mode) as client:
        shown: Any = client
        text = (shown.initialize_result if mode == "legacy" else shown).instructions
    assert text == NO_ROLE_INSTRUCTIONS
