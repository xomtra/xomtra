from pathlib import Path

import pytest
from pydantic import ValidationError

from xomtra_mcp.config import CLAUDE_REDIRECT_URIS, Settings

ENTRA = {
    "XOMTRA_AUTH_MODE": "entra",
    "XOMTRA_BASE_URL": "https://mcp.example.org",
    "XOMTRA_ENTRA_TENANT_ID": "00000000-0000-0000-0000-000000000001",
    "XOMTRA_ENTRA_CLIENT_ID": "00000000-0000-0000-0000-000000000002",
    "XOMTRA_ENTRA_CLIENT_SECRET": "s3cr3t-value",
    "XOMTRA_JWT_SIGNING_KEY": "x" * 48,
    "XOMTRA_AUDIT_PG_HOST": "postgres",
    "XOMTRA_AUDIT_PG_PASSWORD": "audit-pw",
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for key in list(os.environ):
        if key.startswith("XOMTRA_"):
            monkeypatch.delenv(key)


def _set(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def test_ha_is_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # ADR 081: Home Assistant sign-in is the default, Entra ID optional.
    _set(monkeypatch, {k: v for k, v in ENTRA.items() if k != "XOMTRA_AUTH_MODE"})
    with pytest.raises(ValidationError, match="XOMTRA_AUTH_MODE=entra"):
        Settings()
    monkeypatch.delenv("XOMTRA_ENTRA_CLIENT_ID")
    monkeypatch.setenv("XOMTRA_HA_URL", "http://ha.lan:8123")
    assert Settings().auth_mode == "ha"


def test_entra_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, ENTRA)
    s = Settings()
    assert s.auth_mode == "entra"
    assert s.entra_required_scopes == ["mcp.access"]
    # Unset: Entra gets Claude's callbacks in build_auth (test_server.py).
    assert s.allowed_client_redirect_uris is None
    assert "s3cr3t-value" not in repr(s)
    _set(monkeypatch, {"XOMTRA_ALLOWED_CLIENT_REDIRECT_URIS": ""})
    assert Settings().allowed_client_redirect_uris is None
    _set(monkeypatch, {"XOMTRA_ALLOWED_CLIENT_REDIRECT_URIS": CLAUDE_REDIRECT_URIS[0]})
    assert Settings().allowed_client_redirect_uris == CLAUDE_REDIRECT_URIS[:1]


def test_csv_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, ENTRA | {"XOMTRA_ENTRA_REQUIRED_SCOPES": "a, b"})
    assert Settings().entra_required_scopes == ["a", "b"]


def test_entra_requires_values(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, {k: v for k, v in ENTRA.items() if k != "XOMTRA_JWT_SIGNING_KEY"})
    with pytest.raises(ValidationError, match="XOMTRA_JWT_SIGNING_KEY"):
        Settings()


def test_short_signing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, ENTRA | {"XOMTRA_JWT_SIGNING_KEY": "short"})
    with pytest.raises(ValidationError, match="32"):
        Settings()


@pytest.mark.parametrize("tenant", ["common", "organizations", "consumers"])
def test_multi_tenant_rejected(monkeypatch: pytest.MonkeyPatch, tenant: str) -> None:
    _set(monkeypatch, ENTRA | {"XOMTRA_ENTRA_TENANT_ID": tenant})
    with pytest.raises(ValidationError, match="tenant"):
        Settings()


def test_no_auth_only_on_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, {"XOMTRA_AUTH_MODE": "none", "XOMTRA_HOST": "0.0.0.0"})
    with pytest.raises(ValidationError, match="loopback"):
        Settings()
    monkeypatch.setenv("XOMTRA_HOST", "127.0.0.1")
    assert Settings().auth_mode == "none"


def test_entra_requires_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {k: v for k, v in ENTRA.items() if not k.startswith("XOMTRA_AUDIT")}
    _set(monkeypatch, env)
    with pytest.raises(ValidationError, match="XOMTRA_AUDIT_PG_PASSWORD"):
        Settings()


def test_audit_dsn_and_empty_policy_file(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, ENTRA | {"XOMTRA_POLICY_FILE": "", "XOMTRA_AUDIT_PG_PASSWORD": "p'w"})
    s = Settings()
    assert s.policy_file is None
    assert s.audit_dsn is not None
    assert "password='p\\'w'" in s.audit_dsn
    assert "dbname='audit'" in s.audit_dsn


def test_a_left_over_admin_role_does_not_stop_the_admin_gui(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review of #268: XOMTRA_ADMIN_ROLE is gone (ADR 126 A2); a value left in the
    environment is ignored and gives nobody a role."""
    from xomtra_mcp.admin.config import AdminSettings

    monkeypatch.setenv("XOMTRA_ADMIN_ROLE", "xomtra.Reader")
    settings = AdminSettings(auth_mode="none", base_url="https://xomtra.example")
    assert not hasattr(settings, "admin_role")
    # Also from an .env file (the compose edition reads one).
    monkeypatch.delenv("XOMTRA_ADMIN_ROLE")
    env = tmp_path / ".env"
    env.write_text("XOMTRA_ADMIN_ROLE=xomtra.Admin\nXOMTRA_AUTH_MODE=none\n")
    settings = AdminSettings(_env_file=env, base_url="https://xomtra.example")  # type: ignore[call-arg]
    assert settings.auth_mode == "none"
    assert not hasattr(settings, "admin_role")
