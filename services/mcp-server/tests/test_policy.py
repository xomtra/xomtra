from pathlib import Path

import pytest

from xomtra_mcp.data import KNOWN_VIEWS
from xomtra_mcp.identity import Identity
from xomtra_mcp.policy import AccessDenied, Policy, PolicyError

POLICY = Policy.load()


def ident(*roles: str, authenticated: bool = True) -> Identity:
    return Identity(authenticated=authenticated, subject="s", roles=roles)


def test_no_role_only_whoami() -> None:
    access = POLICY.access_for(ident(), KNOWN_VIEWS)
    assert access.can_call("whoami")
    assert not access.can_call("query_sql")
    assert access.allowed_views == []
    unauth = POLICY.access_for(ident("xomtra.Admin", authenticated=False), KNOWN_VIEWS)
    assert not unauth.can_call("query_sql")


def test_reader_and_admin() -> None:
    reader = POLICY.access_for(ident("xomtra.Reader"), KNOWN_VIEWS)
    assert reader.can_call("query_sql")
    assert not reader.can_call("ha_overview")
    assert "catalog_drift" not in reader.allowed_views
    assert not reader.entity_allowed("person.jana")
    assert not reader.entity_allowed("sensor.phone_geocoded_location")
    assert reader.entity_allowed("sensor.temp")
    with pytest.raises(AccessDenied):
        reader.require_entity("device_tracker.phone")
    assert reader.max_rows == 1000
    assert reader.columns_hidden_in("states") == ["attributes"]
    assert reader.columns_hidden_in("entities") == []


def test_roles_are_never_merged() -> None:
    """One access has one role (ADR 126, 127): with a second role, one that lacks a view
    would show the columns and entities the first one hides there."""
    policy = Policy.parse(
        {
            "roles": {
                "A": {
                    "tools": ["query_sql"],
                    "views": ["states"],
                    "deny_entities": ["person.*"],
                    "hide_columns": {"states": ["attributes"]},
                },
                "B": {"tools": ["query_sql"], "views": ["entities"]},
            }
        }
    )
    for roles in (("A", "B"), ("B", "A"), ("A", "Unknown")):
        access = policy.access_for(ident(*roles), KNOWN_VIEWS)
        assert access.allowed_views == [], roles
        assert not access.can_call("query_sql"), roles
        assert access.can_call("whoami"), roles
    same = policy.access_for(ident("A", "A"), KNOWN_VIEWS)
    assert same.columns_hidden_in("states") == ["attributes"]
    assert not same.entity_allowed("person.jana")


def test_unknown_role_ignored() -> None:
    assert not POLICY.access_for(ident("Other"), KNOWN_VIEWS).can_call("search_catalog")


def test_invalid_policies(tmp_path: Path) -> None:
    with pytest.raises(PolicyError):
        Policy.parse({"roles": []})
    with pytest.raises(PolicyError, match="patterns"):
        Policy.parse({"roles": {"R": {"deny_entities": ["x'; drop"]}}})
    with pytest.raises(PolicyError, match="max_rows"):
        Policy.parse({"roles": {"R": {"max_rows": 0}}})
    with pytest.raises(PolicyError, match="hide_columns"):
        Policy.parse({"roles": {"R": {"hide_columns": {"states": ["a) FROM x; --"]}}}})
    with pytest.raises(PolicyError, match="hide_columns"):
        Policy.parse({"roles": {"R": {"hide_columns": ["states"]}}})
    f = tmp_path / "p.yaml"
    f.write_text("roles:\n  R:\n    tools: [whoami, list_views]\n    views: [states]\n")
    access = Policy.load(f).access_for(ident("R"), KNOWN_VIEWS)
    assert access.allowed_views == ["states"]


def test_grant_from_the_admin_page() -> None:
    """ADR 097: deny/allow, attributes, views and rows of the Reader replaced."""
    policy = POLICY.with_grant(
        "xomtra.Reader",
        deny_entities=("person.*", "sensor.secret"),
        allow_entities=("person.jana",),
        hide_attributes=False,
        views=("entities",),
        max_rows=50,
    )
    reader = policy.access_for(ident("xomtra.Reader"), KNOWN_VIEWS)
    assert reader.entity_allowed("person.jana")  # exception
    assert not reader.entity_allowed("person.petr")
    assert not reader.entity_allowed("sensor.secret")
    assert reader.entity_allowed("device_tracker.phone")  # no longer hidden
    assert reader.columns_hidden_in("states") == []
    assert reader.allowed_views == ["entities"]
    assert reader.max_rows == 50
    assert reader.can_call("query_sql")  # tools stay as in the file
    assert not reader.can_call("ha_overview")
    admin = policy.access_for(ident("xomtra.Admin"), KNOWN_VIEWS)
    assert admin.entity_allowed("sensor.secret")
    with pytest.raises(PolicyError):
        POLICY.with_grant(
            "xomtra.Reader",
            deny_entities=("x'; drop",),
            allow_entities=(),
            hide_attributes=True,
            views=None,
            max_rows=None,
        )
