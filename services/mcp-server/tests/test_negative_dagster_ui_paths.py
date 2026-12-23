"""Independent negative tests of the paths to the Dagster UI (ADR 161), which has no
sign-in of its own. Written by another session than the change (ADR 104 point 3).

* The networks as Docker builds them, not as compose.yaml spells them: ``network_mode:
  service:x`` joins the networks of x, a service without ``networks`` joins the default
  network, two keys can name one network. Each rule is proved by mutations it must catch.
* The sign-in in front of the UI fails closed: with the real Caddy and both Caddyfiles,
  any answer of ``/admin/auth/check`` but 2xx, or none, keeps every request from the UI.
"""

from __future__ import annotations

import copy
import http.client
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from .test_negative_public_reach_caddy import (
    CADDY_DIR,
    ROOT,
    _free_port,
    _plain_http,
    caddy_binary,  # noqa: F401 - a fixture
)

COMPOSE_DIR = ROOT / "deploy/compose"
UI = "dagster-webserver"
Stack = dict[str, Any]


def load() -> Stack:
    stack: Stack = yaml.safe_load((COMPOSE_DIR / "compose.yaml").read_text("utf-8"))
    return stack


# ---- Networks ------------------------------------------------------------------------


def networks_of(stack: Stack, name: str) -> set[str]:
    """Names of the Docker networks a service is in; "host" for the host's own."""
    service = stack["services"][name]
    mode = service.get("network_mode")
    if mode is None:
        keys = service.get("networks") or ["default"]
        defined = stack["networks"]
        return {(defined.get(key) or {}).get("name", f"xomtra_{key}") for key in keys}
    if mode.startswith("service:"):
        return networks_of(stack, mode.removeprefix("service:"))
    return {mode}


def check_peers(stack: Stack) -> None:
    ui = networks_of(stack, UI)
    peers = {n for n in stack["services"] if n != UI and networks_of(stack, n) & ui}
    assert peers == {"caddy", "admin", "postgres"}


def check_host_network(stack: Stack) -> None:
    """The host reaches every container, also in internal networks."""
    host = {n for n in stack["services"] if "host" in networks_of(stack, n)}
    assert host == {"secrets-init"}
    assert stack["services"]["secrets-init"]["restart"] == "no"  # ends before the UI starts


def check_definitions(stack: Stack) -> None:
    """Nothing but ``internal``: another driver, a routed gateway or a network made
    outside this file may be reachable from other machines or stacks."""
    for key in stack["services"][UI]["networks"]:
        assert stack["networks"][key] == {"internal": True}, key
    assert "include" not in stack


def check_only_one_ui(stack: Stack) -> None:
    def words(service: dict[str, Any]) -> list[str]:
        parts = [service.get("entrypoint") or [], service.get("command") or []]
        return " ".join(p if isinstance(p, str) else " ".join(p) for p in parts).split()

    serving = {
        n
        for n, s in stack["services"].items()
        if {"dagster-webserver", "dagit"} & set(words(s)) or "dagster dev" in " ".join(words(s))
    }
    assert serving == {UI}


def check_no_docker_socket(stack: Stack) -> None:
    """Whoever holds the socket reaches every container."""
    for name, service in stack["services"].items():
        assert "docker.sock" not in str(service.get("volumes", "")), name
        assert not service.get("privileged"), name


def check_published(stack: Stack) -> None:
    ports = {n: s["ports"] for n, s in stack["services"].items() if s.get("ports")}
    assert ports == {"caddy": ["${XOMTRA_HTTPS_BIND:-0.0.0.0}:443:8443"]}


CHECKS = (
    check_peers,
    check_host_network,
    check_definitions,
    check_only_one_ui,
    check_no_docker_socket,
    check_published,
)


@pytest.mark.parametrize("check", CHECKS, ids=lambda c: c.__name__)
def test_the_stack(check: Callable[[Stack], None]) -> None:
    check(load())


def _new(**service: Any) -> Callable[[Stack], None]:
    return lambda stack: stack["services"].update(new={"image": "x", **service})


def _net(key: str, **definition: Any) -> Callable[[Stack], None]:
    return lambda stack: stack["networks"].update({key: definition})


def _change(name: str, **keys: Any) -> Callable[[Stack], None]:
    return lambda stack: stack["services"][name].update(keys)


def _join(name: str, network: str) -> Callable[[Stack], None]:
    return lambda stack: stack["services"][name]["networks"].append(network)


ROUTED = {"com.docker.network.bridge.gateway_mode_ipv4": "routed"}
MUTATIONS: dict[str, tuple[Callable[[Stack], None], Callable[[Stack], None]]] = {
    "ui back in backend": (check_peers, _join(UI, "backend")),
    "mcp in admin": (check_peers, _join("mcp", "admin")),
    "mcp in dagster": (check_peers, _join("mcp", "dagster")),
    "joins through postgres": (check_peers, _new(network_mode="service:postgres")),
    "joins through caddy": (check_peers, _new(network_mode="service:caddy")),
    "backend is the network dagster": (
        check_peers,
        _net("backend", internal=True, name="xomtra_dagster"),
    ),
    "default network is admin": (
        check_peers,
        lambda s: (_net("default", name="xomtra_admin")(s), _new()(s))[-1],
    ),
    "host network": (check_host_network, _new(network_mode="host")),
    "secrets-init keeps running": (check_host_network, _change("secrets-init", restart="always")),
    "not internal": (check_definitions, _net("dagster")),
    "external": (check_definitions, _net("dagster", internal=True, external=True)),
    "routed": (check_definitions, _net("admin", internal=True, driver_opts=ROUTED)),
    "macvlan": (check_definitions, _net("dagster", internal=True, driver="macvlan")),
    "include": (check_definitions, lambda s: s.update(include=["ui-port.yaml"])),
    "second ui": (check_only_one_ui, _new(command=["dagster-webserver", "-p", "3000"])),
    "daemon as ui": (
        check_only_one_ui,
        _change("dagster-daemon", command="dagster dev -h 0.0.0.0"),
    ),
    "docker socket": (
        check_no_docker_socket,
        _new(volumes=["/var/run/docker.sock:/var/run/docker.sock:ro"]),
    ),
    "ui port": (check_published, _change(UI, ports=["127.0.0.1:3000:3000"])),
    "second port of caddy": (
        check_published,
        lambda s: s["services"]["caddy"]["ports"].append("8081:8081"),
    ),
}


@pytest.mark.parametrize("name", MUTATIONS)
def test_a_new_path_is_caught(name: str) -> None:
    check, mutate = MUTATIONS[name]
    stack = copy.deepcopy(load())
    mutate(stack)
    with pytest.raises(AssertionError):
        check(stack)


def test_no_shipped_file_opens_the_ui_again() -> None:
    """Compose merges an override by itself; the development file is named on purpose."""
    files = {p.name for p in COMPOSE_DIR.iterdir() if p.suffix in {".yaml", ".yml"}}
    assert files == {"compose.yaml", "compose.dev.yaml"}
    dev = yaml.safe_load((COMPOSE_DIR / "compose.dev.yaml").read_text("utf-8"))
    assert "networks" not in dev
    for name, service in dev["services"].items():
        assert not {"networks", "network_mode"} & set(service), name
    assert "ports" not in dev["services"].get(UI, {})
    for path in (COMPOSE_DIR / "compose.yaml", COMPOSE_DIR / ".env.example"):
        assert "XOMTRA_DAGSTER_BIND" not in path.read_text("utf-8"), path.name


# ---- The sign-in in front of the UI --------------------------------------------------


class Recorder:
    """A backend that records its requests and answers with one status."""

    def __init__(self, status: int) -> None:
        self.requests: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _any(self) -> None:
                owner.requests.append(f"{self.command} {self.path}")
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/admin/login")
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST = do_OPTIONS = _any  # noqa: N815

            def log_message(self, *_: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


Start = Callable[[str, int], tuple[int, Recorder, Recorder]]


@pytest.fixture
def start(tmp_path: Path, caddy_binary: str) -> Iterator[Start]:  # noqa: F811
    processes: list[subprocess.Popen[bytes]] = []
    recorders: list[Recorder] = []

    def run(name: str, status: int) -> tuple[int, Recorder, Recorder]:
        admin, ui, mcp = Recorder(status), Recorder(200), Recorder(200)
        recorders.extend((admin, ui, mcp))
        port = _free_port()
        site = (
            "https://{$XOMTRA_LOCAL_HOST} {"
            if name.endswith("local")
            else "{$XOMTRA_PUBLIC_HOST} {"
        )
        text = _plain_http(
            (CADDY_DIR / name).read_text("utf-8"),
            port,
            site,
            {"mcp": mcp, "admin": admin, "dagster": ui},  # type: ignore[dict-item]
        )
        config = tmp_path / f"{name}.{port}"
        config.write_text(text, "utf-8")
        process = subprocess.Popen(  # noqa: S603 - the caddy binary under test
            [caddy_binary, "run", "--config", str(config), "--adapter", "caddyfile"],
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(tmp_path),
                "XDG_DATA_HOME": str(tmp_path),
                "XDG_CONFIG_HOME": str(tmp_path),
                # The client is inside ADMIN_CIDR: only the sign-in is left to stop it.
                "ADMIN_CIDR": "127.0.0.0/8",
                "LAN_CIDR": "127.0.0.0/8",
                "XOMTRA_MCP_FROM": "127.0.0.0/8",
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        processes.append(process)
        for _ in range(100):
            try:
                http.client.HTTPConnection("127.0.0.1", port, timeout=0.2).connect()
            except OSError:
                assert process.poll() is None, "caddy ended"
                time.sleep(0.05)
            else:
                return port, admin, ui
        raise RuntimeError("caddy did not start")

    yield run
    for process in processes:
        process.terminate()
        process.wait(5)
    for recorder in recorders:
        recorder.close()


WEBSOCKET = {
    "Connection": "Upgrade",
    "Upgrade": "websocket",
    "Sec-WebSocket-Version": "13",
    "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
    "Sec-WebSocket-Protocol": "graphql-ws",
}
# What a client may try to pass off as the outcome of the check.
FORGED = {
    "X-xomtra-User": "admin",
    "X-Forwarded-For": "127.0.0.1",
    "X-Forwarded-Method": "GET",
    "X-Forwarded-Uri": "/admin/login",
}
REQUESTS: list[tuple[str, str, dict[str, str]]] = [
    ("GET", "/admin/dagster", {}),
    ("GET", "/admin/dagster/server_info", {}),
    ("GET", "/admin/dagster/server_info", FORGED),
    ("GET", "/admin/dagster/graphql?query=%7Bversion%7D", {}),
    ("POST", "/admin/dagster/graphql", {"Content-Type": "application/json"}),
    ("OPTIONS", "/admin/dagster/graphql", {"Origin": "https://example.com"}),
    ("GET", "/admin/dagster/graphql", WEBSOCKET),
    ("GET", "//admin/dagster/server_info", {}),
    ("GET", "/admin//dagster/server_info", {}),
    ("GET", "/ADMIN/Dagster/server_info", {}),
    ("GET", "/admin/%64agster/server_info", {}),
    ("GET", "/admin/x/../dagster/server_info", {}),
    ("GET", "/mcp/../admin/dagster/server_info", {}),
    ("GET", "/xomtra-ca.crt/../admin/dagster/server_info", {}),
]


def send(port: int, method: str, path: str, headers: dict[str, str]) -> int:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, b"{}" if method == "POST" else None, headers)
        return connection.getresponse().status
    finally:
        connection.close()


CADDYFILES = ["Caddyfile", "Caddyfile.local"]


@pytest.mark.parametrize("name", CADDYFILES)
@pytest.mark.parametrize("status", [302, 401, 403, 404, 500, 503])
def test_a_refused_sign_in_keeps_every_request_from_the_ui(
    start: Start, name: str, status: int
) -> None:
    port, admin, ui = start(name, status)
    for method, path, headers in REQUESTS:
        assert send(port, method, path, headers) >= 300, (method, path)
    assert ui.requests == []
    assert "GET /admin/auth/check" in admin.requests


@pytest.mark.parametrize("name", CADDYFILES)
def test_without_the_admin_gui_the_ui_is_closed(start: Start, name: str) -> None:
    port, admin, ui = start(name, 200)
    admin.close()
    for method, path, headers in REQUESTS:
        assert send(port, method, path, headers) >= 500, (method, path)
    assert ui.requests == []


@pytest.mark.parametrize("name", CADDYFILES)
def test_control_a_signed_in_admin_reaches_the_ui(start: Start, name: str) -> None:
    port, admin, ui = start(name, 200)
    assert send(port, "GET", "/admin/dagster/server_info", {}) == 200
    assert send(port, "POST", "/admin/dagster/graphql", {}) == 200
    assert admin.requests == ["GET /admin/auth/check"] * 2
    assert ui.requests == ["GET /admin/dagster/server_info", "POST /admin/dagster/graphql"]
