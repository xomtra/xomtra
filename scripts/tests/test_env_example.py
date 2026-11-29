"""deploy/compose/.env.example pins no image (#126); its commented lines follow the release."""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_env_example_pins_no_image() -> None:
    """An .env copied from .env.example must not keep old images after an upgrade."""
    text = (REPO / "deploy/compose/.env.example").read_text(encoding="utf-8")
    assert not re.search(r"^XOMTRA_\w+_IMAGE=", text, re.MULTILINE)
    config = (REPO / "addon/xomtra/config.yaml").read_text(encoding="utf-8")
    version = re.search(r'^version: "([^"]+)"$', config, re.MULTILINE)
    assert version
    # release.py bumps the commented lines too: they name the version of this tree.
    for name in ("mcp", "ingest", "caddy"):
        tag = re.escape(version[1])
        line = rf"^#XOMTRA_{name.upper()}_IMAGE=ghcr\.io/xomtra/xomtra-{name}:{tag}$"
        assert re.search(line, text, re.MULTILINE), name
