"""Independent negative tests of the read only allowlist of HAClient (ADR 107 points 1, 4).

Written by another session than the author of the allowlist (ADR 104 point 3), from
ADR 107, docs/security.md section 1 and the contract test ``test_ha_allowlist.py``.
They try to get a command outside the allowlist to Home Assistant, or test code into
the runtime, in ways the author's tests do not cover:

- the client: a payload with the key ``type``, a command that is not a plain string,
  subscriptions to all or to other events, every refusal before anything is sent;
- the contract test of condition 7: does it see code in the runtime packages that
  switches the check off (aliases, ``setattr``/``getattr``, ``type()``, rebinding the
  module's list or function)? It runs the author's checks on small sample files;
- channels beside the WebSocket client: the REST API of Home Assistant;
- point 4: the test helpers are neither in the runtime packages nor in an image.

Tests marked ``xfail(strict=True)`` are findings: they fail today and must pass once
the finding is fixed (then the marker goes, in the same pull request). Each names the
exception of its finding (``raises=``), so a broken harness is red, not expected.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from hacore import HAClient, HACommandNotAllowedError
from hacore.client import READ_COMMANDS
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA

ROOT = Path(__file__).resolve().parents[3]
RUNTIME_SOURCES = [
    ROOT / "packages/hacore/src/hacore",
    ROOT / "services/ingest/src/xomtra_ingest",
    ROOT / "services/mcp-server/src/xomtra_mcp",
]
DOCKERFILES = [
    ROOT / "addon/xomtra/Dockerfile",
    ROOT / "services/mcp-server/Dockerfile",
    ROOT / "services/ingest/Dockerfile",
]


# ---- the client: nothing outside the allowlist reaches Home Assistant ---------------


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "call_service", "domain": "lock", "service": "unlock"},
        {"type": "execute_script", "sequence": []},
        {"type": "subscribe_events"},  # a read command as payload, without event_type
        {"type": "GET_STATES"},  # commands of HA are case-sensitive
        {"type": "get_states "},
    ],
)
async def test_payload_type_cannot_replace_an_allowed_command(
    fake_ha: tuple[FakeHA, str], payload: dict[str, Any]
) -> None:
    fake, url = fake_ha
    async with HAClient(url, VALID_TOKEN) as ha:
        with pytest.raises(HACommandNotAllowedError):
            await ha.send_command("get_states", **payload)
    assert fake.received == []


@pytest.mark.parametrize("command", [None, 1, "", b"get_states", ("get_states",)])
async def test_command_of_another_type_is_refused(
    fake_ha: tuple[FakeHA, str], command: Any
) -> None:
    fake, url = fake_ha
    async with HAClient(url, VALID_TOKEN) as ha:
        with pytest.raises(HACommandNotAllowedError):
            await ha.send_command(command)
    assert fake.received == []


@pytest.mark.parametrize("command", [["get_states"], {"get_states": 1}])
async def test_unhashable_command_is_not_sent(fake_ha: tuple[FakeHA, str], command: Any) -> None:
    """Fail-closed, but not with the refusal of the allowlist (TypeError): nit A3."""
    fake, url = fake_ha
    async with HAClient(url, VALID_TOKEN) as ha:
        with pytest.raises((HACommandNotAllowedError, TypeError)):
            await ha.send_command(command)
    assert fake.received == []


class _LooksAllowed(str):
    """A string that compares equal to an allowed command but is sent as itself."""

    __slots__ = ()

    def __eq__(self, other: object) -> bool:
        return other == "get_states" or str.__eq__(self, other)

    def __hash__(self) -> int:
        return hash("get_states")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Negative tests 2026-11-30 A2 (low): check_command tests membership with == and "
    "hash, json.dumps sends the string's own value; a str subclass passes the check as "
    "get_states and reaches HA as call_service. Only code inside the process can do this.",
)
async def test_str_subclass_cannot_smuggle_a_command(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    async with HAClient(url, VALID_TOKEN) as ha:
        # Refused or answered by HA: both fine here, only what HA received counts.
        with contextlib.suppress(Exception):
            await ha.send_command(_LooksAllowed("call_service"), domain="lock", service="unlock")
    assert "call_service" not in [m.get("type") for m in fake.received]


@pytest.mark.parametrize(
    "event_type",
    [None, "*", "", "STATE_CHANGED", "state_changed ", "call_service", "service_registered"],
)
async def test_subscription_other_than_state_changed_is_never_sent(
    fake_ha: tuple[FakeHA, str], event_type: str | None
) -> None:
    """``*`` is MATCH_ALL in Home Assistant, the same as no event_type."""
    fake, url = fake_ha
    async with HAClient(url, VALID_TOKEN) as ha:
        with pytest.raises(HACommandNotAllowedError):
            await ha.subscribe_events(lambda _: None, event_type)
        # The same subscription built by hand through send_command.
        payload = {} if event_type is None else {"event_type": event_type}
        with pytest.raises(HACommandNotAllowedError):
            await ha.send_command("subscribe_events", **payload)
    assert fake.received == []


@pytest.mark.parametrize(
    "command",
    [
        "subscribe_trigger",
        "subscribe_entities",
        "render_template",
        "execute_script",
        "fire_event",
        "call_service",
        "validate_config",
        "config/entity_registry/remove",
        "config/device_registry/update",
        "auth/long_lived_access_token",
        "auth/refresh_tokens",
        "config/auth/delete",
        "recorder/import_statistics",
        "recorder/clear_statistics",
        "backup/generate",
        "supervisor/api",
        "hassio/update/addon",
    ],
)
async def test_commands_beside_the_reads_are_refused(
    fake_ha: tuple[FakeHA, str], command: str
) -> None:
    """Writes and side doors of HA's WebSocket API that the author's list does not name."""
    assert command not in READ_COMMANDS
    fake, url = fake_ha
    async with HAClient(url, VALID_TOKEN) as ha:
        with pytest.raises(HACommandNotAllowedError):
            await ha.send_command(command)
    assert fake.received == []


async def test_refusal_does_not_disturb_the_connection(fake_ha: tuple[FakeHA, str]) -> None:
    """No message id is used up and the next read gets its own answer."""
    fake, url = fake_ha
    async with HAClient(url, VALID_TOKEN) as ha:
        with pytest.raises(HACommandNotAllowedError):
            await ha.send_command("call_service", domain="lock", service="unlock")
        await ha.get_states()
    assert [(m["type"], m["id"]) for m in fake.received] == [("get_states", 1)]


def test_the_only_write_exception_is_sent_only_where_adr_084_decided() -> None:
    """``auth/delete_refresh_token`` is allowed for every connection (finding A4, low):
    today it is sent only by ``delete_ha_session`` with the token of the person signing
    in. A literal anywhere else in the runtime code is a new write: not covered by 084."""
    found = []
    for base in RUNTIME_SOURCES:
        for path in sorted(base.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Constant) and node.value == "auth/delete_refresh_token":
                    found.append(str(path.relative_to(ROOT)))
    assert sorted(found) == [
        "packages/hacore/src/hacore/client.py",  # the allowlist itself
        "services/mcp-server/src/xomtra_mcp/ha_auth.py",
    ]


# ---- the contract test of condition 7 on sample runtime files ----------------------


def _contract_module() -> ModuleType:
    path = Path(__file__).with_name("test_ha_allowlist.py")
    spec = importlib.util.spec_from_file_location("_xomtra_contract_under_test", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _contract_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> bool:
    """Run the author's runtime-code checks on one sample file; True = flagged."""
    package = tmp_path / "packages/hacore/src/hacore"
    package.mkdir(parents=True)
    (package / "sample.py").write_text(textwrap.dedent(source))
    contract = _contract_module()
    monkeypatch.setattr(contract, "ROOT", tmp_path)
    monkeypatch.setattr(contract, "RUNTIME_SOURCES", [package])
    checks = [
        contract.test_nothing_in_the_runtime_code_bypasses_the_allowlist,
        contract.test_every_subscription_of_the_runtime_code_is_allowed,
        contract.test_runtime_code_does_not_import_the_test_helpers,
    ]
    for check in checks:
        try:
            check()
        except (AssertionError, pytest.fail.Exception):
            return True
    try:
        literal, dynamic = contract._sent_commands()
    except AssertionError:
        return True
    return bool(literal - READ_COMMANDS or set(dynamic) - set(contract.DYNAMIC_CALLS))


#: Bypasses the contract test sees today (the harness works).
SEEN = {
    "subclass": """
        from hacore import HAClient
        class Mine(HAClient):
            pass
    """,
    "subclass by module path": """
        import hacore.client
        class Mine(hacore.client.HAClient):
            pass
    """,
    "check replaced on an instance": """
        def f(ha):
            ha._check_command = lambda message: None
    """,
    "check replaced on the class": """
        from hacore import HAClient
        HAClient._check_command = lambda self, message: None
    """,
    "raw socket": """
        async def f(ha):
            await ha._ws.send('{"type": "call_service"}')
    """,
    "literal write command": """
        async def f(ha):
            await ha.send_command("call_service", domain="lock", service="unlock")
    """,
    "command built at run time": """
        async def f(ha, domain):
            await ha.send_command(f"config/{domain}/update")
    """,
    "payload unpacked from a dict": """
        async def f(ha, payload):
            await ha.send_command("get_states", **payload)
    """,
    "subscription to all events": """
        async def f(ha, cb):
            await ha.subscribe_events(cb)
    """,
    "test helpers imported": """
        from xomtra_testing.unrestricted import UnrestrictedHAClient
    """,
    "test helpers imported lazily": """
        def f():
            import xomtra_testing.onboarding
    """,
}

#: Bypasses the contract test does not see (finding A1, low): each switches the
#: allowlist off for the whole process or for one client without the words it scans for.
UNSEEN = {
    "module function rebound": """
        import hacore.client
        hacore.client.check_command = lambda message: None
    """,
    "module allowlist rebound": """
        import hacore.client
        hacore.client.READ_COMMANDS = hacore.client.READ_COMMANDS | {"call_service"}
    """,
    "check replaced with setattr": """
        def f(ha):
            setattr(ha, "_check_command", lambda message: None)
    """,
    "raw socket through getattr": """
        async def f(ha):
            await getattr(ha, "_ws").send('{"type": "call_service"}')
    """,
    "subclass through an alias": """
        from hacore import HAClient as Base
        class Mine(Base):
            pass
    """,
    "subclass built with type()": """
        from hacore import HAClient
        Mine = type("Mine", (HAClient,), {"_check_command": lambda self, message: None})
    """,
    "test helpers through importlib": """
        import importlib
        Unrestricted = importlib.import_module("xomtra_testing.unrestricted")
    """,
}


@pytest.mark.parametrize("source", SEEN.values(), ids=SEEN.keys())
def test_contract_test_sees_the_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    assert _contract_flags(tmp_path, monkeypatch, source)


def test_contract_test_accepts_clean_runtime_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without this, the bypass tests would pass on a harness that flags everything."""
    source = """
        async def f(ha, cb):
            await ha.send_command("get_states")
            await ha.subscribe_events(cb, "state_changed")
    """
    assert not _contract_flags(tmp_path, monkeypatch, source)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Negative tests 2026-11-30 A1 (low): the contract test looks for subclasses by "
    "name, for _check_command/_send/_ws as attributes and for imports by statement; "
    "rebinding hacore.client.check_command or READ_COMMANDS, setattr/getattr, an alias, "
    "type() or importlib switch the allowlist off unseen.",
)
@pytest.mark.parametrize("source", UNSEEN.values(), ids=UNSEEN.keys())
def test_contract_test_sees_the_hidden_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    assert _contract_flags(tmp_path, monkeypatch, source)


# ---- channels beside the WebSocket client ------------------------------------------

#: REST endpoints of Home Assistant (and the Supervisor proxy) that change something.
#: The allowlist guards only the WebSocket client; a request here would pass it by.
REST_WRITES = re.compile(
    r"api/(services|events|states|intent|template|config/|backup|hassio/|error/)"
    r"|supervisor/(addons|core/(api|restart|stop|update)|host|backups|store)"
)


def _runtime_strings() -> list[tuple[str, int, str]]:
    found = []
    for base in RUNTIME_SOURCES:
        for path in sorted(base.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    found.append((str(path.relative_to(ROOT)), node.lineno, node.value))
    return found


def test_runtime_code_calls_no_rest_endpoint_that_writes() -> None:
    """The REST API takes the same token as the WebSocket API and bypasses the
    allowlist (POST /api/services/lock/unlock); the runtime code may not name it."""
    hits = [
        f"{f}:{line} {value[:60]!r}"
        for f, line, value in _runtime_strings()
        if REST_WRITES.search(value) and "\n" not in value
    ]
    assert hits == []


def test_runtime_http_calls_to_home_assistant_are_only_the_sign_in() -> None:
    """HTTP towards HA: only /auth/authorize, /auth/token and /auth/revoke (ADR 081,
    084); anything else is a channel the allowlist does not see."""
    paths = {
        value
        for _, _, value in _runtime_strings()
        if value.startswith("/auth/") and "\n" not in value
    }
    paths = {p.split("?", 1)[0] for p in paths}
    assert paths <= {
        "/auth/authorize",
        "/auth/token",
        "/auth/revoke",
        "/auth/callback",
        "/auth/check",
    }


# ---- point 4: test code out of the runtime -----------------------------------------

TEST_LIKE = re.compile(r"(^|_)(test|tests|testing|fake|fakes|mock|mocks|stub|onboarding)(_|$)")


def test_runtime_packages_have_no_test_modules() -> None:
    names = [
        str(path.relative_to(ROOT))
        for base in RUNTIME_SOURCES
        for path in base.rglob("*.py")
        if TEST_LIKE.search(path.stem) or path.name == "conftest.py"
    ]
    assert names == []


def test_runtime_code_imports_no_test_framework() -> None:
    banned = ("pytest", "unittest", "xomtra_testing", "hacore.testing", "hacore.onboarding")
    found = []
    for base in RUNTIME_SOURCES:
        for path in sorted(base.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text())):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    names = [node.module or ""]
                found += [
                    f"{path.relative_to(ROOT)}:{node.lineno} {n}"
                    for n in names
                    if n.split(".")[0] in banned or n in banned
                ]
    assert found == []


def test_test_helpers_are_not_installed() -> None:
    """In an interpreter that ignores PYTHONPATH and the working directory (as in an
    image) the test helpers cannot be imported; only pytest's ``pythonpath`` adds them."""
    script = (
        "import importlib.util as u, sys;"
        "print(sys.argv[1:] and [m for m in sys.argv[1:] if u.find_spec(m)])"
    )
    out = subprocess.run(  # noqa: S603 - our own interpreter, fixed arguments
        [sys.executable, "-I", "-c", script, "xomtra_testing", "fake_ha"],
        capture_output=True,
        text=True,
        check=True,
        cwd="/",
    ).stdout.strip()
    assert out == "[]"
    for module in ("hacore.testing", "hacore.onboarding"):
        out = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-I",
                "-c",
                f"import importlib.util as u; print(u.find_spec({module!r}))",
            ],
            capture_output=True,
            text=True,
            check=True,
            cwd="/",
        ).stdout.strip()
        assert out == "None", module


def test_test_helpers_are_not_a_workspace_member() -> None:
    import tomllib

    workspace = tomllib.loads((ROOT / "pyproject.toml").read_text())
    members = workspace["tool"]["uv"]["workspace"]["members"]
    assert all(not m.startswith("testing") for m in members)
    assert not (ROOT / "testing/pyproject.toml").exists()
    assert not (ROOT / "testing/xomtra_testing/pyproject.toml").exists()


def _dockerignore_includes(path: str) -> bool:
    """Whether ``.dockerignore`` lets ``path`` into the build context (last match wins,
    as Docker does; patterns ``**`` and ``dir/**`` are enough for this file)."""
    included = True
    for raw in (ROOT / ".dockerignore").read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        pattern = line.removeprefix("!").rstrip("/")
        regex = re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
        if re.fullmatch(regex, path) or re.fullmatch(regex + "/.*", path):
            included = negate
    return included


@pytest.mark.parametrize(
    "path",
    [
        "testing/xomtra_testing/fake_ha.py",
        "testing/xomtra_testing/onboarding.py",
        "testing/xomtra_testing/unrestricted.py",
        "packages/hacore/tests/test_client.py",
        "packages/hacore/tests/contract/conftest.py",
        "services/mcp-server/tests/test_server.py",
    ],
)
def test_test_code_is_not_in_the_build_context(path: str) -> None:
    assert (ROOT / path).exists(), path  # keeps the list honest
    assert not _dockerignore_includes(path)


def test_dockerignore_check_lets_the_runtime_in() -> None:
    assert _dockerignore_includes("packages/hacore/src/hacore/client.py")


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_images_copy_no_test_code(dockerfile: Path) -> None:
    text = dockerfile.read_text()
    copies = re.findall(r"^\s*(?:COPY|ADD)\s+(?:--\S+\s+)*(.+)$", text, re.MULTILINE)
    assert copies
    for line in copies:
        sources = line.split()[:-1]
        assert "." not in sources, f"{dockerfile.name}: {line}"
        assert "./" not in sources, f"{dockerfile.name}: {line}"
        assert not any(s.startswith(("testing", "./testing")) for s in sources), line
    assert "PYTHONPATH" not in text
    assert "xomtra_testing" not in text


def test_addon_services_do_not_extend_the_python_path() -> None:
    rootfs = ROOT / "addon/xomtra/rootfs"
    found = [
        str(p.relative_to(ROOT))
        for p in rootfs.rglob("*")
        if p.is_file() and re.search(r"PYTHONPATH|xomtra_testing|/testing\b", p.read_text())
    ]
    assert found == []
