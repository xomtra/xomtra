"""xomtra MCP server."""

import re
from importlib.metadata import PackageNotFoundError, version

# The package carries the PEP 440 spelling of the release (0.15.0rc1); tags, images,
# the news channel and the desktop extension use SemVer (0.15.0-rc.1, scripts/release.py).
_PEP440_PRE = re.compile(r"(\d+\.\d+\.\d+)(a|b|rc)(\d+)", re.ASCII)
_SEMVER_PRE = {"a": "alpha", "b": "beta", "rc": "rc"}


def semver(package_version: str) -> str:
    """SemVer of a PEP 440 release version; a final or unknown version is unchanged."""
    m = _PEP440_PRE.fullmatch(package_version)
    if m is None:
        return package_version
    return f"{m.group(1)}-{_SEMVER_PRE[m.group(2)]}.{m.group(3)}"


try:
    __version__ = semver(version("xomtra-mcp"))
except PackageNotFoundError:  # pragma: no cover - source checkout without install
    __version__ = "0.0.0"
