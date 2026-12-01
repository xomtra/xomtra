"""Negative tests: default networks of the admin GUI and the MCP endpoint (#205).

Written by a session other than the author of the change (ADR 103/104). Connections that
Docker forwards through its own proxy reach Caddy from the gateway of a Docker network,
by default in 172.16.0.0/12 (172.17-172.31). The defaults of ``ADMIN_CIDR`` and
``LAN_CIDR`` must therefore leave that range out, stay private, and reach Caddy's
``remote_ip`` matchers unchanged in both access modes.

Known residual (not tested here): Docker's default address pools continue in
192.168.0.0/16 once 172.17-172.31 are used up; a host with that many networks needs
``ADMIN_CIDR`` set (docs/setup/docker.md).
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "deploy/compose/compose.yaml"
ENV_EXAMPLE = ROOT / "deploy/compose/.env.example"
CADDY = ROOT / "deploy/caddy"
DOCKER_BRIDGES = ipaddress.ip_network("172.16.0.0/12")
VARS = ("ADMIN_CIDR", "LAN_CIDR")


def _caddy_env() -> dict[str, str]:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    (caddy,) = [s for s in services.values() if "ADMIN_CIDR" in (s.get("environment") or {})]
    return caddy["environment"]


def _default(var: str) -> str:
    value = _caddy_env()[var]
    match = re.fullmatch(r"\$\{" + var + r":-([^}]*)\}", value)
    # ':-' (not '-'): an empty value in .env, as .env.example has it, takes the default.
    assert match, f"{var} in compose.yaml is {value!r}, expected ${{{var}:-<networks>}}"
    return match.group(1)


def _networks(value: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    return [ipaddress.ip_network(n, strict=True) for n in value.split()]


@pytest.mark.parametrize("var", VARS)
def test_default_leaves_out_dockers_networks(var: str) -> None:
    nets = _networks(_default(var))
    assert nets
    for net in nets:
        if net.version == 4:
            assert not net.overlaps(DOCKER_BRIDGES), f"{var}: {net} overlaps {DOCKER_BRIDGES}"
        assert net.is_private, f"{var}: {net} is not a private network"
        assert net.prefixlen >= 7, f"{var}: {net} is too wide"
    for gateway in ("172.17.0.1", "172.18.0.1", "172.31.0.1", "172.20.5.1"):
        addr = ipaddress.ip_address(gateway)
        assert not any(addr in n for n in nets), f"{var} lets {gateway} through"


@pytest.mark.parametrize("var", VARS)
def test_env_example_does_not_bring_the_range_back(var: str) -> None:
    lines = [
        line
        for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
        if line.startswith(f"{var}=")
    ]
    assert len(lines) == 1
    value = lines[0].split("=", 1)[1].strip()
    if value:
        assert value == _default(var)
        assert not any(n.overlaps(DOCKER_BRIDGES) for n in _networks(value) if n.version == 4)


def test_admin_cidr_is_the_default_of_both_modes() -> None:
    """compose.yaml gives Caddy the same default in both modes, and nothing else in
    deploy/ re-adds 172.16.0.0/12 or Docker's networks."""
    assert _default("ADMIN_CIDR") == _default("LAN_CIDR")
    for path in [*CADDY.iterdir(), COMPOSE, ENV_EXAMPLE]:
        if path.is_file():
            text = "\n".join(
                line
                for line in path.read_text(encoding="utf-8").splitlines()
                if not line.lstrip().startswith("#")
            )
            assert "172.16." not in text, path
            assert "private_ranges" not in text, path


@pytest.mark.parametrize(
    ("name", "gates"),
    [
        ("Caddyfile", {"@admin_net": "ADMIN_CIDR"}),
        ("Caddyfile.local", {"@admin_net": "ADMIN_CIDR", "@lan": "LAN_CIDR"}),
    ],
)
def test_caddy_matches_the_peer_address_only(name: str, gates: dict[str, str]) -> None:
    """The gates use remote_ip (the TCP peer), not client_ip, and no trusted proxies:
    a header such as X-Forwarded-For cannot move a request into ADMIN_CIDR."""
    text = (CADDY / name).read_text(encoding="utf-8")
    for matcher, var in gates.items():
        assert re.search(rf"{matcher}\s+remote_ip\s+\{{\${var}\}}\s*$", text, re.M), matcher
    assert "client_ip" not in text
    assert "trusted_proxies" not in text
    # /admin is refused when the address is outside ADMIN_CIDR.
    admin = text[text.index("@admin path /admin /admin/*") :]
    admin = admin[: admin.index("@admin_net") + 2000]
    assert re.search(r"handle\s*\{\s*import refuse 403", admin)
