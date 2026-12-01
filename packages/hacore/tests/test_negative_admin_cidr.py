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


def _block(text: str, head: str) -> str:
    """The body of the first block that starts with ``head {`` (braces matched)."""
    m = re.search(re.escape(head) + r"\s*\{", text)
    assert m, head
    depth, start = 1, m.end()
    for i in range(start, len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return text[start:i]
    raise AssertionError(f"unclosed block {head}")


def _children(body: str) -> list[tuple[str, str]]:
    """Direct child blocks of a block body: (head, body)."""
    out, depth, start, head_from = [], 0, 0, 0
    for i, ch in enumerate(body):
        if ch == "{":
            if depth == 0:
                head = body[head_from:i].strip().splitlines()[-1].strip()
                start = i + 1
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                out.append((head, body[start:i]))
                head_from = i + 1
        elif ch == "\n" and depth == 0:
            head_from = i + 1
    return out


def _gate(text: str, route: str, matcher: str, var: str) -> None:
    """``handle <route>`` holds exactly: ``handle <matcher>`` (allowed) and a bare
    ``handle`` that refuses with 403; the matcher is ``remote_ip {$<var>}`` in that block
    or the enclosing site."""
    # Placeholders such as {$ADMIN_CIDR} and {args[0]} are not blocks.
    plain = re.sub(r"\{(\$[A-Z_]+|args\[\d\]|env\.[A-Z_]+)\}", r"<\1>", text)
    body = _block(plain, f"handle {route}")
    kids = [h for h, _ in _children(body)]
    assert kids == [f"handle {matcher}", "handle"], (route, kids)
    refuse = dict(_children(body))["handle"]
    assert refuse.strip() == "import refuse 403 Forbidden", route
    assert re.search(rf"^\s*{matcher}\s+remote_ip\s+\{{\${var}\}}\s*$", text, re.M), matcher
    assert len(re.findall(rf"^\s*{matcher}\s", text, re.M)) == 1, f"{matcher} defined twice"


@pytest.mark.parametrize(
    ("name", "gates"),
    [
        ("Caddyfile", [("@admin", "@admin_net", "ADMIN_CIDR")]),
        (
            "Caddyfile.local",
            [("@admin", "@admin_net", "ADMIN_CIDR"), ("@mcp", "@lan", "LAN_CIDR")],
        ),
    ],
)
def test_caddy_gates_routes_by_the_peer_address(
    name: str, gates: list[tuple[str, str, str]]
) -> None:
    """/admin (and /mcp in the local mode) pass only from their range, everything else
    gets 403; the gates use remote_ip (the TCP peer), not client_ip, and no trusted
    proxies, so a header such as X-Forwarded-For cannot move a request into the range."""
    text = (CADDY / name).read_text(encoding="utf-8")
    assert re.search(r"^\s*@admin\s+path\s+/admin\s+/admin/\*\s*$", text, re.M)
    if name == "Caddyfile.local":
        assert re.search(r"^\s*@mcp\s+path\s+/mcp\s+/mcp/\*", text, re.M)
    for route, matcher, var in gates:
        _gate(text, route, matcher, var)
    assert "client_ip" not in text
    assert "trusted_proxies" not in text
