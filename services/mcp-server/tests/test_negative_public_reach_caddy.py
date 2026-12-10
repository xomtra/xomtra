"""Independent negative tests of who reaches what through Caddy in each reach (ADR 126
E, G1, O17; RM-043 PR 5, xomtra#303), and of /mcp without a valid token.

Written by another session than the change (ADR 104 point 3). The routing tests run the
real Caddy with the real ``Caddyfile`` / ``Caddyfile.local``: only the TLS lines and the
global options are replaced (plain HTTP on 127.0.0.1) and the backends point to local
recorders; the filter comes from running ``deploy/caddy/start.sh`` itself. Every
request comes from 127.0.0.1, so ``ADMIN_CIDR``, ``LAN_CIDR`` and ``CLAUDE_IP_RANGES``
of 192.0.2.0/24 make it an outside client. The binary is ``XOMTRA_TEST_CADDY``, else
``caddy`` on ``PATH``, else the one of the pinned base image of deploy/caddy/Dockerfile
through Docker (the CI test job); without any they are skipped, in CI they fail.

* direct + Home Assistant sign-in: the admin GUI and the Dagster UI stay behind
  ``ADMIN_CIDR`` for every spelling of the path and every forwarding header; /healthz
  stays internal; /mcp and the OAuth endpoints do reach the MCP server (control).
* direct + any other sign-in: only the browser steps reach the MCP server, also with a
  spoofed X-Forwarded-For; a filter of only blanks matches nobody.
* none: nothing reaches a backend from outside ``LAN_CIDR``, and no OAuth endpoint is
  served even inside it.
* /mcp of the direct reach refuses every request without a valid token (no header, a
  random or malformed bearer, another scheme), before any session or tool.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx2
import pytest
from pydantic import SecretStr

from xomtra_mcp.access import READER, MemoryAccessStore
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.guidelines import Guidelines
from xomtra_mcp.reader_filter import CachedReaderFilter
from xomtra_mcp.tokens import MemoryTokenStore

ROOT = Path(__file__).parents[3]
CADDY_DIR = ROOT / "deploy/caddy"
OUTSIDE = "192.0.2.0/24"
# The runtime base of deploy/caddy/Dockerfile: its binary routes like ours (the DNS
# plugin is not under test) and is static, so it runs on the host.
CADDY_BASE = re.findall(
    r"^FROM (caddy:\S+-alpine@sha256:[0-9a-f]{64})", (CADDY_DIR / "Dockerfile").read_text(), re.M
)


def _docker_ok() -> bool:
    if shutil.which("docker") is None:
        return False
    info = subprocess.run(
        ["docker", "info", "--format", "{{.ServerVersion}}"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return info.returncode == 0


@pytest.fixture(scope="session")
def caddy_binary(tmp_path_factory: pytest.TempPathFactory) -> str:
    """XOMTRA_TEST_CADDY, else caddy on PATH, else the binary of the pinned base image
    through Docker (the CI test job has a daemon). In CI a missing binary fails: these
    are the only tests of the routing itself."""
    found = os.environ.get("XOMTRA_TEST_CADDY") or shutil.which("caddy")
    if found:
        return found
    if CADDY_BASE and _docker_ok():
        out = tmp_path_factory.mktemp("caddy-bin")
        name = f"xomtra-neg303-{os.getpid()}"
        subprocess.run(  # noqa: S603
            ["docker", "create", "--name", name, CADDY_BASE[0]],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
        )
        try:
            subprocess.run(  # noqa: S603
                ["docker", "cp", f"{name}:/usr/bin/caddy", str(out / "caddy")],  # noqa: S607
                capture_output=True,
                text=True,
                check=True,
            )
        finally:
            subprocess.run(  # noqa: S603
                ["docker", "rm", "-f", name],  # noqa: S607
                capture_output=True,
                check=False,
            )
        return str(out / "caddy")
    if os.environ.get("CI") == "true":
        pytest.fail("no caddy binary in CI (XOMTRA_TEST_CADDY, PATH or Docker)")
    pytest.skip("no caddy binary (XOMTRA_TEST_CADDY, PATH or a Docker daemon)")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Backend:
    """Records the paths a backend got; answers 200 with its name."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.paths: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _any(self) -> None:
                owner.paths.append(self.path)
                body = owner.name.encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_HEAD = do_DELETE = do_OPTIONS = _any  # noqa: N815

            def log_message(self, *_: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Proxy:
    def __init__(self, port: int, backends: dict[str, Backend]) -> None:
        self.base = f"http://127.0.0.1:{port}"
        self.backends = backends

    def get(self, path: str, **headers: str) -> httpx2.Response:
        # Raw path: httpx2 must not normalise /./ or %2F away before Caddy sees it.
        with httpx2.Client(base_url=self.base, timeout=5) as c:
            req = c.build_request("GET", "/", headers=headers)
            req.url = req.url.copy_with(raw_path=path.encode())
            return c.send(req)

    def reached(self, name: str) -> list[str]:
        return self.backends[name].paths


def _filter_from_start_script(tmp_path: Path, env: dict[str, str]) -> str:
    fake = tmp_path / "caddy"
    fake.write_text('#!/bin/sh\nprintf "%s" "$XOMTRA_MCP_FROM"\n', encoding="utf-8")
    fake.chmod(0o755)
    out = subprocess.run(  # noqa: S603 - our own script
        ["/bin/sh", str(CADDY_DIR / "start.sh")],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout


def _plain_http(text: str, port: int, site: str, backends: dict[str, Backend]) -> str:
    """The real Caddyfile on plain HTTP: global options and TLS lines replaced."""
    text = re.sub(
        r"\A(?:#[^\n]*\n|\n)*\{\n.*?\n\}\n", "{\n\tadmin off\n}\n", text, count=1, flags=re.S
    )
    text = re.sub(r"\n\ttls \{\n.*?\n\t\}\n", "\n", text, count=1, flags=re.S)
    text = text.replace("\ttls internal\n", "")
    text = text.replace(site, f"http://127.0.0.1:{port} {{", 1)
    # The second site of the local file (CA for the admin app) is not under test.
    text = re.sub(r"\nhttp://:8081 \{.*\Z", "\n", text, flags=re.S)
    for host, b in (
        ("mcp:8000", "mcp"),
        ("admin:8100", "admin"),
        ("dagster-webserver:3000", "dagster"),
    ):
        text = text.replace(host, f"127.0.0.1:{backends[b].port}")
    assert "tls" not in re.sub(r"#.*", "", text), "a TLS line was left"
    return text


@pytest.fixture
def run_caddy(tmp_path: Path, caddy_binary: str) -> Iterator[object]:
    procs: list[subprocess.Popen[bytes]] = []
    backends: list[Backend] = []

    def start(local: bool, env: dict[str, str]) -> Proxy:
        bs = {n: Backend(n) for n in ("mcp", "admin", "dagster")}
        backends.extend(bs.values())
        port = _free_port()
        name, site = (
            ("Caddyfile.local", "https://{$XOMTRA_LOCAL_HOST} {")
            if local
            else ("Caddyfile", "{$XOMTRA_PUBLIC_HOST} {")
        )
        conf = tmp_path / f"{name}.{port}"
        conf.write_text(_plain_http((CADDY_DIR / name).read_text(), port, site, bs))
        proc = subprocess.Popen(  # noqa: S603 - the caddy binary under test
            [caddy_binary, "run", "--config", str(conf), "--adapter", "caddyfile"],
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(tmp_path),
                "XDG_DATA_HOME": str(tmp_path),
                "XDG_CONFIG_HOME": str(tmp_path),
                **env,
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        procs.append(proc)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
                return Proxy(port, bs)
            except OSError:
                if proc.poll() is not None:
                    raise RuntimeError(proc.stderr.read().decode() if proc.stderr else "") from None
                time.sleep(0.05)
        raise RuntimeError("caddy did not start")

    yield start
    for p in procs:
        p.terminate()
        p.wait(5)
    for b in backends:
        b.close()


PUBLIC_ENV = {
    "XOMTRA_PUBLIC_REACH": "direct",
    # As compose hands over the reach written in .env (only that one opens /mcp).
    "XOMTRA_PUBLIC_REACH_WRITTEN": "direct",
    "XOMTRA_PUBLIC_HOST": "xomtra.example.com",
    "ACME_EMAIL": "dev@xomtra.com",
    "CLOUDFLARE_API_TOKEN": "t",
    "ADMIN_CIDR": OUTSIDE,
}
SPOOF = {
    "X-Forwarded-For": "192.0.2.5",
    "X-Real-IP": "192.0.2.5",
    "Forwarded": "for=192.0.2.5",
    "CF-Connecting-IP": "192.0.2.5",
    "True-Client-IP": "192.0.2.5",
}
ADMIN_PATHS = [
    "/admin",
    "/admin/",
    "/admin/users",
    "/admin/dagster",
    "/admin/dagster/runs",
    "/ADMIN/",
    "/Admin/dagster/",
    "/%61dmin/",
    "/admin%2F",
    "/admin%2fdagster",
    "//admin/",
    "/./admin/",
    "/x/../admin/",
    "/admin/./dagster/",
    "/admin;x=1",
    "/admin/..%2f..%2fadmin/",
    "/%2e/admin/",
    "/mcp/../admin/",
    "/admin/auth/check",
]


def _start(run_caddy: object, tmp_path: Path, local: bool, env: dict[str, str]) -> Proxy:
    if not local:
        env = env | {"XOMTRA_MCP_FROM": _filter_from_start_script(tmp_path, env)}
    return run_caddy(local, env)  # type: ignore[operator, no-any-return]


@pytest.mark.parametrize("sign_in", ["ha", "entra"])
def test_admin_and_dagster_stay_behind_admin_cidr(
    run_caddy: object, tmp_path: Path, sign_in: str
) -> None:
    env = PUBLIC_ENV | {"XOMTRA_AUTH_MODE": sign_in, "CLAUDE_IP_RANGES": OUTSIDE}
    proxy = _start(run_caddy, tmp_path, False, env)
    for path in ADMIN_PATHS:
        for headers in ({}, SPOOF):
            resp = proxy.get(path, **headers)
            assert resp.text not in {"admin", "dagster"}, (path, headers)
    assert proxy.reached("admin") == []
    assert proxy.reached("dagster") == []
    # Whatever reached the MCP server is no admin path it could answer.
    for p in proxy.reached("mcp"):
        assert not re.match(r"(?i)/+admin(/|$)", p), p


def test_admin_cidr_lets_the_admin_network_in(run_caddy: object, tmp_path: Path) -> None:
    """Control: the same proxy with 127.0.0.0/8 in ADMIN_CIDR reaches the admin GUI."""
    env = PUBLIC_ENV | {"ADMIN_CIDR": "127.0.0.0/8", "XOMTRA_AUTH_MODE": "ha"}
    proxy = _start(run_caddy, tmp_path, False, env)
    assert proxy.get("/admin/").text == "admin"
    assert proxy.get("/admin/dagster/").text == "dagster"


def test_the_open_mcp_reaches_the_server_and_healthz_stays_internal(
    run_caddy: object, tmp_path: Path
) -> None:
    proxy = _start(run_caddy, tmp_path, False, PUBLIC_ENV | {"XOMTRA_AUTH_MODE": "ha"})
    for path in ("/mcp", "/token", "/register", "/.well-known/oauth-authorization-server"):
        assert proxy.get(path).text == "mcp", path  # control: open with the HA sign-in
    for path in ("/healthz", "/HEALTHZ", "/Healthz"):
        assert proxy.get(path).status_code == 404, path
    assert not any(p.lower() == "/healthz" for p in proxy.reached("mcp"))


@pytest.mark.parametrize("sign_in", ["entra", "none", "HA"])
def test_without_the_ha_sign_in_only_browser_steps_reach_the_server(
    run_caddy: object, tmp_path: Path, sign_in: str
) -> None:
    env = PUBLIC_ENV | {"XOMTRA_AUTH_MODE": sign_in, "CLAUDE_IP_RANGES": OUTSIDE}
    proxy = _start(run_caddy, tmp_path, False, env)
    closed = [
        "/mcp",
        "/mcp/",
        "/MCP",
        "/mcp/x",
        "/token",
        "/register",
        "/revoke",
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource/mcp",
        "/healthz",
        "/",
        "/anything",
        "//mcp",
        "/./mcp",
        "/x/../mcp",
        "/%6dcp",
    ]
    for path in closed:
        for headers in ({}, SPOOF):
            assert proxy.get(path, **headers).text != "mcp", (path, headers)
    assert proxy.reached("mcp") == []
    for path in ("/authorize", "/consent", "/auth/callback"):
        assert proxy.get(path).text == "mcp", path  # control: the user's own browser


def test_a_filter_of_blanks_matches_nobody(run_caddy: object, tmp_path: Path) -> None:
    """start.sh accepts CLAUDE_IP_RANGES of only blanks with Entra; Caddy must then
    refuse everyone, not treat the empty list as 'any'."""
    env = PUBLIC_ENV | {"XOMTRA_AUTH_MODE": "entra", "CLAUDE_IP_RANGES": "   "}
    proxy = _start(run_caddy, tmp_path, False, env)
    assert proxy.get("/mcp").status_code == 403
    assert proxy.reached("mcp") == []


LOCAL_ENV = {
    "XOMTRA_PUBLIC_REACH": "none",
    "XOMTRA_LOCAL_HOST": "xomtra.home.arpa",
    "LAN_CIDR": OUTSIDE,
    "ADMIN_CIDR": OUTSIDE,
}


def test_reach_none_serves_nothing_outside_the_lan(run_caddy: object, tmp_path: Path) -> None:
    proxy = _start(run_caddy, tmp_path, True, LOCAL_ENV)
    paths = [
        "/mcp",
        "/mcp/",
        "/.well-known/oauth-protected-resource",
        "/authorize",
        "/consent",
        "/auth/callback",
        "/token",
        "/register",
        "/healthz",
        "/",
        *ADMIN_PATHS,
    ]
    for path in paths:
        for headers in ({}, SPOOF):
            assert proxy.get(path, **headers).text not in {"mcp", "admin", "dagster"}, path
    for name in ("mcp", "admin", "dagster"):
        assert proxy.reached(name) == [], name


def test_reach_none_offers_no_oauth_even_in_the_lan(run_caddy: object, tmp_path: Path) -> None:
    proxy = _start(run_caddy, tmp_path, True, LOCAL_ENV | {"LAN_CIDR": "127.0.0.0/8"})
    assert proxy.get("/mcp").text == "mcp"  # control: the LAN reaches /mcp
    for path in (
        "/authorize",
        "/consent",
        "/auth/callback",
        "/token",
        "/register",
        "/.well-known/oauth-authorization-server",
        "/healthz",
    ):
        assert proxy.get(path).text != "mcp", path


# ---- /mcp of the direct reach without a valid token ------------------------------------

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "negative-303", "version": "0"},
    },
}


class StubData:
    def __getattr__(self, name: str) -> object:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *_a, **_k: {}


@pytest.fixture
def direct_settings(monkeypatch: pytest.MonkeyPatch) -> object:
    """Settings as compose passes them for the direct reach (no XOMTRA_ACCESS_MODE)."""
    from xomtra_mcp.config import Settings

    for var in list(os.environ):
        if var.startswith("XOMTRA_"):
            monkeypatch.delenv(var)
    monkeypatch.setenv("XOMTRA_PUBLIC_REACH", "direct")
    monkeypatch.setenv("XOMTRA_ACCESS_MODE", "")
    settings = Settings(
        auth_mode="ha",
        base_url="https://xomtra.example.com",  # type: ignore[arg-type]
        ha_url="http://ha.invalid:8123",
        jwt_signing_key=SecretStr("k" * 40),
        audit_pg_host="postgres",
        audit_pg_password=SecretStr("pw"),
    )
    assert settings.access_mode == "public"
    return settings


HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
WHOAMI = {
    "jsonrpc": "2.0",
    "id": 2,
    "method": "tools/call",
    "params": {"name": "whoami", "arguments": {}},
}


async def _session(
    settings: object, store: MemoryTokenStore, headers: dict[str, str]
) -> tuple[list[httpx2.Response], MemoryAuditSink]:
    """initialize, initialized, whoami (and GET) on /mcp of create_server's app -> responses."""
    from xomtra_mcp.server import create_server

    audit = MemoryAuditSink()
    srv = create_server(
        settings,  # type: ignore[arg-type]
        data=StubData(),  # type: ignore[arg-type]
        audit=audit,
        tokens=store,
        access=MemoryAccessStore(),
        guidelines=Guidelines(None),
        reader_filter=CachedReaderFilter(dict),
    )
    app = srv.http_app()
    out: list[httpx2.Response] = []
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="https://xomtra.example.com"
        ) as http,
    ):
        h = dict(headers)
        out.append(await http.post("/mcp", json=INIT, headers=h))
        if sid := out[-1].headers.get("mcp-session-id"):
            h["mcp-session-id"] = sid
        note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        out.append(await http.post("/mcp", json=note, headers=h))
        out.append(await http.post("/mcp", json=WHOAMI, headers=h))
        if out[0].status_code != 200:
            # A refused session only: an accepted GET opens an endless event stream.
            out.append(await http.get("/mcp", headers=h))
    return out, audit


@pytest.fixture
def no_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a: object, **_k: object) -> object:
        raise OSError("no outbound connection in this test")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


async def test_control_a_personal_token_is_served_and_audited(
    direct_settings: object, no_egress: None
) -> None:
    """Control for the refusals below: the same server and sink record a tool call."""
    store = MemoryTokenStore()
    _, token = store.issue(
        owner="Jana", description="laptop", role=READER, created_by="ha:u1", expires_at=None
    )
    responses, audit = await _session(
        direct_settings, store, HEADERS | {"authorization": f"Bearer {token}"}
    )
    assert responses[0].status_code == 200, responses[0].text
    assert responses[2].status_code == 200, responses[2].text
    assert [r.tool for r in audit.records] == ["whoami"]


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "",
        "Bearer",
        "Bearer ",
        "Bearer garbage",
        "Bearer xmt_" + "A" * 43,
        "Bearer eyJhbGciOiJub25lIn0.eyJzdWIiOiJ4In0.",
        "Basic YWRtaW46YWRtaW4=",
        "bearer xmt_",
        "Token xmt_abc",
    ],
)
async def test_mcp_refuses_every_request_without_a_valid_token(
    direct_settings: object, no_egress: None, authorization: str | None
) -> None:
    headers = dict(HEADERS)
    if authorization is not None:
        headers["authorization"] = authorization
    responses, audit = await _session(direct_settings, MemoryTokenStore(), headers)
    for resp in responses:
        assert resp.status_code == 401, (authorization, resp.status_code, resp.text)
        assert "mcp-session-id" not in resp.headers
        assert resp.headers.get("www-authenticate", "").lower().startswith("bearer")
    assert audit.records == []


REFUSAL = r"contradict|none or direct|not supported yet|local or public"


@pytest.mark.parametrize(
    ("value", "former"),
    [("direct", "local"), ("none", "public"), ("tunnel", ""), ("internet", ""), ("", "open")],
)
def test_settings_refuse_a_wrong_or_contradicting_reach(
    monkeypatch: pytest.MonkeyPatch, value: str, former: str
) -> None:
    """Fail-closed: the MCP server and the admin GUI do not start on a reach they do
    not know or that contradicts the former variable; only the reach causes the refusal
    (the same settings with a consistent reach start, control)."""
    from xomtra_mcp.admin.config import AdminSettings
    from xomtra_mcp.config import Settings

    for var in list(os.environ):
        if var.startswith("XOMTRA_"):
            monkeypatch.delenv(var)
    monkeypatch.setenv("XOMTRA_AUTH_MODE", "none")
    monkeypatch.setenv("XOMTRA_PUBLIC_REACH", "none")
    assert Settings().access_mode == "local"  # control
    assert AdminSettings().access_mode == "local"
    monkeypatch.setenv("XOMTRA_PUBLIC_REACH", value)
    monkeypatch.setenv("XOMTRA_ACCESS_MODE", former)
    with pytest.raises(ValueError, match=REFUSAL):
        Settings()
    with pytest.raises(ValueError, match=REFUSAL):
        AdminSettings()


def test_settings_cannot_be_widened_by_an_init_argument(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reach in the environment wins over a contradicting access_mode argument."""
    from xomtra_mcp.config import Settings

    monkeypatch.setenv("XOMTRA_AUTH_MODE", "none")
    monkeypatch.setenv("XOMTRA_PUBLIC_REACH", "none")
    monkeypatch.delenv("XOMTRA_ACCESS_MODE", raising=False)
    with pytest.raises(ValueError, match="contradict"):
        Settings(access_mode="public")
