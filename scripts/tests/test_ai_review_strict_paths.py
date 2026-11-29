"""Which pull requests the AI review never lets through without a review (strict)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ai_review_paths", SCRIPTS / "ai_review.py")
assert _spec
assert _spec.loader
ai = importlib.util.module_from_spec(_spec)
sys.modules["ai_review_paths"] = ai
_spec.loader.exec_module(ai)

REPO = SCRIPTS.parent


def strict_for(monkeypatch: pytest.MonkeyPatch, *names: str, old: str = "") -> str | None:
    def fake_github(method: str, path: str, *_: Any, **__: Any) -> Any:
        return [{"filename": n, "previous_filename": old or None} for n in names]

    monkeypatch.setattr(ai, "github", fake_github)
    return ai.strict("o/r", 7, ["infra"])


@pytest.mark.parametrize(
    "name",
    [
        "services/mcp-server/src/xomtra_mcp/ha_auth.py",
        "services/mcp-server/src/xomtra_mcp/tokens.py",
        "services/mcp-server/src/xomtra_mcp/sqlguard.py",
        "services/mcp-server/src/xomtra_mcp/policy.yaml",
        "services/mcp-server/src/xomtra_mcp/admin/session.py",
        "packages/hacore/src/hacore/secretstore.py",
        "packages/hacore/src/hacore/secrets_init.py",
        "deploy/caddy/Caddyfile",
    ],
)
def test_sign_in_roles_tokens_and_secrets_are_strict(monkeypatch, name) -> None:
    reason = strict_for(monkeypatch, "docs/x.md", name)
    assert reason
    assert name in reason


def test_a_rename_out_of_the_security_code_is_strict(monkeypatch) -> None:
    old = "services/mcp-server/src/xomtra_mcp/access.py"
    assert strict_for(monkeypatch, "services/mcp-server/src/xomtra_mcp/old_access.py", old=old)


@pytest.mark.parametrize(
    "name",
    [
        "services/mcp-server/src/xomtra_mcp/admin/app.py",
        "services/mcp-server/src/xomtra_mcp/server.py",
        "addon/xomtra/config.yaml",
        "packages/hacore/src/hacore/anomalies.py",
        "services/mcp-server/tests/test_tokens.py",
    ],
)
def test_other_product_code_stays_ordinary(monkeypatch, name) -> None:
    """Kept narrow on purpose: these change in most pull requests (admin pages, tool
    descriptions, the version of every release)."""
    assert strict_for(monkeypatch, name) is None


def test_every_security_path_exists() -> None:
    """A renamed or removed module must not drop out of the list unnoticed: a listed file
    exists as named, a prefix matches at least one file."""
    for prefix in ai.SECURITY_PATHS:
        if prefix.endswith(".py"):
            assert (REPO / prefix).is_file(), prefix
        else:
            parent, stem = (REPO / prefix).parent, (REPO / prefix).name
            assert any(p.name.startswith(stem) for p in parent.iterdir()), prefix
