"""Entry point: ``xomtra-mcp`` / ``python -m xomtra_mcp``."""

from __future__ import annotations

import logging
import sys

from hacore.lake import LakeSettings
from hacore.secretstore import readable_foreign_files
from xomtra_mcp.config import Settings
from xomtra_mcp.data import DataAccess
from xomtra_mcp.server import create_server

logger = logging.getLogger("xomtra_mcp")


def build_data(settings: Settings) -> DataAccess | None:
    if not settings.data_enabled:
        return None
    resolver = settings.time_zone_resolver()
    try:
        lake = LakeSettings.from_env()
    except ValueError as err:
        logger.warning("Data tools disabled: %s", err)
        return None
    return DataAccess.from_settings(
        lake,
        timezone=lambda: resolver.name,
        query_timeout=settings.query_timeout_seconds,
    )


def main() -> None:
    if foreign := readable_foreign_files():
        # The MCP server faces clients: with another service's keys (the settings key,
        # the admin's session key, the superuser's password) it must not run.
        names = ", ".join(p.name for p in foreign)
        print(
            f"xomtra: refusing to start, the secrets of other services are readable "
            f"({names}); the MCP server must run as its own user (ADR 107)",
            file=sys.stderr,
        )
        raise SystemExit(1)
    settings = Settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    server = create_server(settings, data=build_data(settings))
    # The token verifier alone reads the client header, and only from the proxy it is
    # given; uvicorn's own proxy headers would also trust the loopback (N296-3).
    server.run(
        transport="http",
        host=settings.host,
        port=settings.port,
        show_banner=False,
        uvicorn_config={"proxy_headers": False},
    )


if __name__ == "__main__":
    main()
