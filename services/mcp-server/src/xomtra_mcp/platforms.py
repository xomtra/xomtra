"""Allowed platforms: the callback hosts whose OAuth connectors may be confirmed
(ADR 126 E, O14; table ``access.platform``, migration 0011).

Any host may register a client (O10). Only a connector whose callback goes to an
enabled host here can be confirmed. Hosts match exactly (no subdomains, no wildcards);
``loopback`` stands for local apps (``http://127.0.0.1``, ``http://[::1]``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

LOOPBACK = "loopback"
# Prefilled at the upgrade (O14); local apps are off until an admin switches them on.
DEFAULTS: tuple[tuple[str, bool], ...] = (
    ("claude.ai", True),
    ("claude.com", True),
    ("grok.com", True),
    ("chatgpt.com", True),
    ("deepseek.com", True),
    (LOOPBACK, False),
)
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"^{_LABEL}(?:\.{_LABEL})+$")


@dataclass(slots=True)
class Platform:
    host: str
    enabled: bool
    changed_at: datetime | None = None
    changed_by: str | None = None


def host_name(text: str) -> str | None:
    """The host an admin typed, as stored; None for anything that is no plain host name
    (a scheme, path, port, wildcard, user info or an IP address)."""
    if not text.isascii():  # lower() would turn e.g. the Kelvin sign into k
        return None
    host = text.strip().lower().rstrip(".")
    if host == LOOPBACK:
        return host
    # A last label that starts with a digit is an IP address or a numeric host (0x7f.0x1).
    if len(host) > 253 or not _HOST.match(host) or host.rsplit(".", 1)[-1][0].isdigit():
        return None
    return host


# access.callback_platform (migration 0012) in Python, for the memory store; a test pins
# that both give the same platform for the same callbacks (one normalisation, M4).
_CALLBACK = re.compile(r"^(https?)://([^][/:?#@\s\\]+|\[[0-9a-fA-F:.]+\])(:[0-9]{1,5})?([/?#]|$)")


def callback_platform(uri: str | None) -> str | None:
    """The platform of an OAuth callback: the lowercase host of an https callback,
    ``loopback`` only for http://127.0.0.1 and http://[::1]; None for anything else."""
    m = _CALLBACK.match(uri or "")
    if m is None or (m[3] and not 1 <= int(m[3][1:]) <= 65535):
        return None
    if m[1] == "http":
        return LOOPBACK if m[2] in ("127.0.0.1", "[::1]") else None
    host = m[2].lower()
    return None if host == LOOPBACK or host.startswith("[") else host


def label(host: str) -> str:
    return "local apps (127.0.0.1, [::1])" if host == LOOPBACK else host
