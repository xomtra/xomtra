"""XOMTRA_PUBLIC_REACH replaces XOMTRA_ACCESS_MODE (ADR 126 O17, RM-043 PR 5b)."""

from __future__ import annotations

import pytest

from hacore.reach import access_mode, from_env


@pytest.mark.parametrize(
    ("reach", "mode", "expected"),
    [
        (None, None, None),
        ("", "", None),
        ("none", None, "local"),
        ("direct", None, "public"),
        (None, "local", "local"),
        (None, "public", "public"),
        ("none", "local", "local"),
        ("direct", "public", "public"),
        # compose passes the former value as the reach when only it is set
        ("public", "public", "public"),
        ("local", "", "local"),
    ],
)
def test_conversion(reach: str | None, mode: str | None, expected: str | None) -> None:
    assert access_mode(reach, mode) == expected


@pytest.mark.parametrize(
    ("reach", "mode", "message"),
    [
        ("direct", "local", "contradict"),
        ("none", "public", "contradict"),
        ("tunnel", None, "not supported yet"),
        ("Direct", None, "none or direct"),
        ("internet", None, "none or direct"),
        (None, "open", "local or public"),
    ],
)
def test_refused(reach: str | None, mode: str | None, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        access_mode(reach, mode)


def test_from_env() -> None:
    assert from_env({"XOMTRA_PUBLIC_REACH": "direct"}) == "public"
    assert from_env({}) is None


def test_the_template_does_not_set_a_reach() -> None:
    """`init-env.sh --fill` appends active template lines to an existing .env: an active
    reach would contradict XOMTRA_ACCESS_MODE=public (review of #303, M1)."""
    from pathlib import Path

    text = (Path(__file__).parents[3] / "deploy/compose/.env.example").read_text()
    active = [line for line in text.splitlines() if line.startswith("XOMTRA_PUBLIC_REACH=")]
    assert active == []


@pytest.mark.parametrize(
    ("reach", "mode"), [(" direct ", None), ("none\n", None), (None, " public")]
)
def test_blanks_are_refused_like_start_sh(reach: str | None, mode: str | None) -> None:
    """N303-2: start.sh refuses a value with blanks, so Python does not strip them."""
    with pytest.raises(ValueError, match="must be"):
        access_mode(reach, mode)
