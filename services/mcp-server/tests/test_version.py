"""The version shown and sent is SemVer, also for a pre-release (0.15.0-rc.1)."""

from __future__ import annotations

from importlib import metadata

import pytest

from hacore.news import fetch
from xomtra_mcp import __version__, semver
from xomtra_mcp.admin.news_card import version_matches
from xomtra_mcp.desktop import manifest


@pytest.mark.parametrize(
    ("package", "expected"),
    [
        ("0.15.0rc1", "0.15.0-rc.1"),
        ("1.2.3a4", "1.2.3-alpha.4"),
        ("1.2.3b2", "1.2.3-beta.2"),
        ("0.14.1", "0.14.1"),
        ("0.0.0", "0.0.0"),
        ("0.15.0.dev1", "0.15.0.dev1"),  # not a release: unchanged, refused below
    ],
)
def test_semver(package: str, expected: str) -> None:
    assert semver(package) == expected


def test_prerelease_user_agent() -> None:
    assert fetch.user_agent(semver("0.15.0rc1"), "compose") == "xomtra/0.15.0-rc.1 (compose)"
    with pytest.raises(ValueError, match="not allowed"):
        fetch.user_agent(semver("0.15.0.dev1"), "compose")


def test_prerelease_in_feed_range() -> None:
    mine = semver("0.15.0rc1")
    assert version_matches(">=0.14.1,<0.15.0", mine)
    assert not version_matches(">=0.15.0", mine)


def test_the_installed_version_is_what_is_sent() -> None:
    """The value the admin passes to the news job and the card, and the desktop
    manifest default: SemVer of the installed package, accepted by the User-Agent."""
    assert __version__ == semver(metadata.version("xomtra-mcp"))
    assert fetch.user_agent(__version__, "compose") == f"xomtra/{__version__} (compose)"
    assert version_matches(f">=0.0.1,<={__version__}", __version__)
    assert manifest()["version"] == __version__
