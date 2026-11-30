"""A Home Assistant client without xomtra's read only allowlist, for tests only.

Tests use it to prepare a throwaway Home Assistant (users, tokens, states, statistics)
and to check what Home Assistant itself refuses. Runtime code never imports this
package (contract in ``test_ha_allowlist.py``).
"""

from __future__ import annotations

from typing import Any

from hacore.client import HAClient


class UnrestrictedHAClient(HAClient):
    """:class:`hacore.HAClient` that sends any command."""

    def _check_command(self, message: dict[str, Any], *, sign_in: bool = False) -> None:
        return
