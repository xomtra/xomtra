"""The Dagster daemon runs under an init process (``init: true``).

It replaces its code server every minute. A code server that has started a run leaves the
resource tracker of Python's ``multiprocessing`` behind; the orphan goes to PID 1, and the
daemon as PID 1 does not reap it: one zombie per run.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

COMPOSE = Path(__file__).resolve().parents[2] / "deploy" / "compose" / "compose.yaml"


def _services() -> dict[str, dict[str, Any]]:
    services: dict[str, dict[str, Any]] = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))[
        "services"
    ]
    return services


def test_every_dagster_daemon_has_an_init() -> None:
    daemons = {
        name: s for name, s in _services().items() if "dagster-daemon" in str(s.get("command"))
    }
    assert "dagster-daemon" in daemons
    for name, service in daemons.items():
        assert service.get("init") is True, name
