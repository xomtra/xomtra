"""Contract of the compose file with ADR 125: a capped service does not swap above its
cap (point 2), Postgres and SeaweedFS stay uncapped until measured (point 7b), and no
service gets the Docker socket for the memory check (point 5)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "deploy/compose/compose.yaml"
CAPPED = {"mcp", "ingest-stream", "dagster-daemon", "dagster-webserver", "admin"}


def services() -> dict[str, dict[str, Any]]:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


def test_every_capped_service_has_memswap_equal_to_its_cap() -> None:
    capped = {name: s for name, s in services().items() if "mem_limit" in s}
    assert set(capped) == CAPPED  # a new capped service is a decision (ADR 125)
    for name, s in capped.items():
        assert s.get("memswap_limit") == s["mem_limit"], name


def test_memswap_never_without_a_cap() -> None:
    for name, s in services().items():
        assert "memswap_limit" not in s or "mem_limit" in s, name


def test_catalog_and_object_store_stay_uncapped() -> None:
    all_services = services()
    for name in ("postgres", "seaweedfs"):
        assert name in all_services
        assert "mem_limit" not in all_services[name], name


def test_no_service_mounts_the_docker_socket() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert "docker.sock" not in text
