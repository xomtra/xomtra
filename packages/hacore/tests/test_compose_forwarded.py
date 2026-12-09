"""Contract of the compose file with the last address of a personal token (ADR 126 O16,
RM-043 PR 4a-3b): mcp trusts X-Forwarded-For from any peer, so its port stays unpublished,
the peers that reach it are pinned, and Caddy sets the header itself."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "deploy/compose/compose.yaml"
CADDY = ROOT / "deploy/caddy"
# Every service that shares a network with mcp, and so can send it a forged header. A
# new one is a decision: it could write the last address of a token.
PEERS = {
    "caddy",
    "postgres",
    "postgres-init",
    "migrate",
    "seaweedfs",
    "ducklake-init",
    "ingest-stream",
    "dagster-daemon",
    "dagster-webserver",
    "admin",
}


def services() -> dict[str, dict[str, Any]]:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


def _networks(service: dict[str, Any]) -> set[str]:
    nets = service.get("networks") or []
    return set(nets) if not isinstance(nets, dict) else set(nets.keys())


def test_mcp_trusts_forwarded_headers_only_unpublished() -> None:
    mcp = services()["mcp"]
    assert mcp["environment"]["FORWARDED_ALLOW_IPS"] == "*"
    assert "ports" not in mcp
    assert mcp.get("network_mode") is None


def test_the_peers_of_mcp_are_pinned() -> None:
    all_services = services()
    mine = _networks(all_services["mcp"])
    peers = {n for n, s in all_services.items() if n != "mcp" and _networks(s) & mine}
    assert peers == PEERS


def test_caddy_sets_x_forwarded_for_itself() -> None:
    """Caddy drops X-Forwarded-For from clients unless trusted_proxies is set; nothing
    may set it or pass a client's value on."""
    for path in CADDY.glob("Caddyfile*"):
        text = path.read_text(encoding="utf-8")
        assert "trusted_proxies" not in text, path
        assert "X-Forwarded-For" not in text, path
