"""Reachability from the internet (ADR 126 G, O17; RM-043 PR 5b).

``XOMTRA_PUBLIC_REACH=none|direct|tunnel`` replaces ``XOMTRA_ACCESS_MODE=local|public``:
``none`` is the LAN only (the former ``local``), ``direct`` a public host with a
forwarded port 443 (the former ``public``; fixed or dynamic IP). ``tunnel`` follows in
a later release. Until then the old variable keeps working and is converted; both set
to different modes stop the start.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

AccessMode = Literal["local", "public"]
# The former names are accepted as reaches too, so compose can pass one value.
REACH_TO_MODE: dict[str, AccessMode] = {
    "none": "local",
    "direct": "public",
    "local": "local",
    "public": "public",
}
MODES: tuple[AccessMode, ...] = ("local", "public")


def access_mode(reach: str | None, mode: str | None) -> AccessMode | None:
    """The access mode from the two variables, or None when neither is set.

    Raises ValueError for an unknown or not yet supported reach, or a contradiction.
    """
    # Blanks are not stripped: start.sh refuses " none" too, so every service stops
    # on the same value (N303-2).
    reach = reach or None
    mode = mode or None
    if reach is None:
        if mode is None:
            return None
        for known in MODES:
            if mode == known:
                return known
        raise ValueError(f"XOMTRA_ACCESS_MODE must be local or public, not '{mode}'")
    if reach == "tunnel":
        raise ValueError("XOMTRA_PUBLIC_REACH=tunnel is not supported yet, use none or direct")
    if reach not in REACH_TO_MODE:
        raise ValueError(f"XOMTRA_PUBLIC_REACH must be none or direct, not '{reach}'")
    converted = REACH_TO_MODE[reach]
    if mode is not None and mode != converted:
        raise ValueError(
            f"XOMTRA_PUBLIC_REACH={reach} and XOMTRA_ACCESS_MODE={mode} contradict each "
            "other: keep one of them in .env (local = none, public = direct)"
        )
    return converted


def from_env(env: Mapping[str, str]) -> AccessMode | None:
    return access_mode(env.get("XOMTRA_PUBLIC_REACH"), env.get("XOMTRA_ACCESS_MODE"))
