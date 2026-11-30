"""Contract of the read only allowlist of HAClient (ADR 107 points 1, 4 and condition 7).

The allowlist ``hacore.client.READ_COMMANDS`` is what keeps xomtra read only towards
Home Assistant, which has no read-only tokens. These tests check both directions:

- every command the runtime code sends (``send_command``/``subscribe_events``) is in the
  allowlist, and every entry of the allowlist is used by the runtime code, so the list
  is complete and has no dead entries;
- a command name the scan cannot read (a variable) is allowed only when listed in
  ``DYNAMIC_CALLS`` with what it names; nothing in the runtime code bypasses the check:
  no subclass of HAClient (also under an alias or with ``type()``), and no use of the
  allowlist, its check or the raw socket outside client.py (attribute, name, or string
  for ``setattr``/``getattr``), so they cannot be rebound;
- the runtime code does not import the test helpers (``xomtra_testing``).

The client side (refusal before sending, every read passes) is tested against the fake
Home Assistant; that Home Assistant itself refuses a non-admin token is the contract
test ``test_admin_only_commands_are_refused``.
"""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

import pytest

from hacore import HAClient, HACommandNotAllowedError
from hacore.client import READ_COMMANDS, SUBSCRIBABLE_EVENTS, check_command
from hacore.registry import REGISTRY_COMMANDS
from xomtra_testing.fake_ha import VALID_TOKEN, FakeHA

ROOT = Path(__file__).resolve().parents[3]
RUNTIME_SOURCES = [
    ROOT / "packages/hacore/src/hacore",
    ROOT / "services/ingest/src/xomtra_ingest",
    ROOT / "services/mcp-server/src/xomtra_mcp",
]
CLIENT = "packages/hacore/src/hacore/client.py"

#: Calls whose command is not a string literal: (file, enclosing function, source of the
#: argument) -> what it names. All of them iterate or index REGISTRY_COMMANDS, checked
#: separately below. A new call with a variable, also in the same file, is not covered.
DYNAMIC_CALLS = {
    (
        "packages/hacore/src/hacore/exclusions.py",
        "fetch_no_ingest",
        "REGISTRY_COMMANDS['entities']",
    ): "registry",
    (
        "packages/hacore/src/hacore/exclusions.py",
        "fetch_no_ingest",
        "REGISTRY_COMMANDS['devices']",
    ): "registry",
    (
        "packages/hacore/src/hacore/ingest.py",
        "sync_registries",
        "cmd",
    ): "values of REGISTRY_COMMANDS",
    (
        "packages/hacore/src/hacore/ingest.py",
        "known_entity_ids",
        "REGISTRY_COMMANDS['entities']",
    ): "registry",
    (
        "packages/hacore/src/hacore/registry.py",
        "fetch_registries",
        "cmd",
    ): "values of REGISTRY_COMMANDS",
}
#: Commands HAClient sends from its own methods (ping, subscribe, unsubscribe); derived
#: from client.py by test_client_commands_are_what_the_client_sends.
CLIENT_COMMANDS = {"ping", "subscribe_events", "unsubscribe_events"}


def _runtime_files() -> list[tuple[str, ast.Module]]:
    return [
        (str(path.relative_to(ROOT)), ast.parse(path.read_text()))
        for base in RUNTIME_SOURCES
        for path in sorted(base.rglob("*.py"))
    ]


def _calls(name: str) -> list[tuple[str, str, ast.Call]]:
    """(file, enclosing function, call) of every ``.name(...)`` in the runtime code."""
    found = []
    for file, tree in _runtime_files():
        functions = [
            f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef)
        ]
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == name
            ):
                inner = [
                    f for f in functions if f.lineno <= node.lineno <= (f.end_lineno or f.lineno)
                ]
                function = max(inner, key=lambda f: f.lineno).name if inner else "?"
                found.append((file, function, node))
    return found


def _command_argument(call: ast.Call, position: int, keyword: str) -> ast.expr | None:
    if len(call.args) > position:
        return call.args[position]
    return next((k.value for k in call.keywords if k.arg == keyword), None)


def _sent_commands() -> tuple[set[str], list[tuple[str, str, str]]]:
    """Literal commands of the runtime code, and the calls with a non-literal one."""
    literal: set[str] = set()
    dynamic: list[tuple[str, str, str]] = []
    for file, function, call in _calls("send_command"):
        arg = _command_argument(call, 0, "command_type")
        assert arg is not None, f"{file}:{call.lineno} send_command without a command"
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            literal.add(arg.value)
        else:
            dynamic.append((file, function, ast.unparse(arg)))
        # A payload must not replace the command: send_command("get_states", type=...).
        assert all(k.arg not in {"type", None} for k in call.keywords), (
            f"{file}:{call.lineno} send_command with a payload that could set its type"
        )
    return literal, dynamic


def test_every_command_of_the_runtime_code_is_allowed() -> None:
    literal, dynamic = _sent_commands()
    assert literal - READ_COMMANDS == set()
    assert sorted(set(dynamic) - set(DYNAMIC_CALLS)) == []
    assert set(REGISTRY_COMMANDS.values()) <= READ_COMMANDS


def test_every_subscription_of_the_runtime_code_is_allowed() -> None:
    for file, function, call in _calls("subscribe_events"):
        arg = _command_argument(call, 1, "event_type")
        if isinstance(arg, ast.Constant):
            assert arg.value in SUBSCRIBABLE_EVENTS, f"{file}:{call.lineno}"
        else:
            assert arg is not None, f"{file}:{call.lineno} subscription to all events"
            key = (file, function, ast.unparse(arg))
            assert key in DYNAMIC_CALLS, f"{file}:{call.lineno}"


def test_allowlist_has_no_unused_entry() -> None:
    """An entry nobody sends is a permission nobody needs: remove it."""
    literal, _ = _sent_commands()
    used = literal | set(REGISTRY_COMMANDS.values()) | CLIENT_COMMANDS
    assert READ_COMMANDS - used == set()


def test_client_commands_are_what_the_client_sends() -> None:
    """CLIENT_COMMANDS is read from client.py (messages built as ``{"type": ...}`` and
    its own ``send_command`` calls), so removing one there fails the unused-entry test."""
    tree = ast.parse((ROOT / CLIENT).read_text())
    sent = {
        value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant)
        and key.value == "type"
        and isinstance(value, ast.Constant)
        and isinstance(value.value, str)
    }
    sent |= {
        c.args[0].value
        for c in ast.walk(tree)
        if isinstance(c, ast.Call)
        and isinstance(c.func, ast.Attribute)
        and c.func.attr == "send_command"
        and c.args
        and isinstance(c.args[0], ast.Constant)
    }
    # "auth" is the handshake before the allowlist applies (no command).
    assert sent - {"auth", "get_config", "get_states"} == CLIENT_COMMANDS


def test_runtime_sources_cover_every_workspace_member() -> None:
    """A new package or service is scanned as well (its src/ must be listed)."""
    members = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["uv"]["workspace"]
    sources = {
        package
        for pattern in members["members"]
        for member in ROOT.glob(pattern)
        for package in (member / "src").glob("*")
        if package.is_dir() and (package / "__init__.py").exists()
    }
    assert sources == set(RUNTIME_SOURCES)


def test_documented_dynamic_calls_still_exist() -> None:
    _, dynamic = _sent_commands()
    subscriptions = {
        (file, function, ast.unparse(arg))
        for file, function, call in _calls("subscribe_events")
        if (arg := _command_argument(call, 1, "event_type")) is not None
    }
    assert set(DYNAMIC_CALLS) - set(dynamic) - subscriptions == set()


#: Names only client.py may use: the allowlist, its check and the raw socket. Used
#: anywhere else (attribute, name, or a string for setattr/getattr) they could switch the
#: allowlist off for one client or the whole process.
CLIENT_INTERNALS = {
    "_check_command",
    "_send",
    "_ws",
    "check_command",
    "READ_COMMANDS",
    "SUBSCRIBABLE_EVENTS",
    "SIGN_IN_COMMAND",
}


def test_nothing_in_the_runtime_code_bypasses_the_allowlist() -> None:
    for file, tree in _runtime_files():
        if file == CLIENT:
            continue
        for node in ast.walk(tree):
            where = f"{file}:{getattr(node, 'lineno', '?')}"
            if isinstance(node, ast.ClassDef):
                bases = {ast.unparse(b).rsplit(".", 1)[-1] for b in node.bases}
                assert "HAClient" not in bases, f"{where} subclass of HAClient"
            if isinstance(node, ast.alias) and node.name.endswith("HAClient"):
                assert node.asname is None, f"{where} HAClient imported under another name"
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "type"
                and len(node.args) == 3
            ):
                pytest.fail(f"{where} class built with type()")
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                assert node.name not in CLIENT_INTERNALS, where
            name = (
                node.attr
                if isinstance(node, ast.Attribute)
                else node.id
                if isinstance(node, ast.Name)
                else node.value
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
                else None
            )
            if name in CLIENT_INTERNALS:
                pytest.fail(f"{where} uses {name} of HAClient")


TEST_HELPERS = ("xomtra_testing", "hacore.testing", "hacore.onboarding")


def test_runtime_code_does_not_import_the_test_helpers() -> None:
    """Import statements and any string naming the helpers (importlib, __import__)."""
    for file, tree in _runtime_files():
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                names = [node.value]
            for name in names:
                assert not name.startswith(TEST_HELPERS), f"{file}:{node.lineno} {name}"


# ---- the client itself --------------------------------------------------------------


@pytest.mark.parametrize("command", sorted(READ_COMMANDS - CLIENT_COMMANDS))
async def test_every_allowed_read_reaches_home_assistant(
    fake_ha: tuple[FakeHA, str], command: str
) -> None:
    fake, url = fake_ha
    async with HAClient(url, VALID_TOKEN) as ha:
        await ha.send_command(command)
        await ha.ping()
        unsubscribe = await ha.subscribe_events(lambda _: None, "state_changed")
        await unsubscribe()
    assert [m["type"] for m in fake.received] == [
        command,
        "ping",
        "subscribe_events",
        "unsubscribe_events",
    ]


@pytest.mark.parametrize("event_type", [None, "call_service", "homeassistant_stop"])
async def test_subscription_to_other_events_is_refused(
    fake_ha: tuple[FakeHA, str], event_type: str | None
) -> None:
    fake, url = fake_ha
    async with HAClient(url, VALID_TOKEN) as ha:
        with pytest.raises(HACommandNotAllowedError):
            await ha.subscribe_events(lambda _: None, event_type)
    assert fake.received == []


async def test_payload_cannot_replace_the_command(fake_ha: tuple[FakeHA, str]) -> None:
    fake, url = fake_ha
    async with HAClient(url, VALID_TOKEN) as ha:
        with pytest.raises(HACommandNotAllowedError):
            await ha.send_command("get_states", type="call_service", domain="lock")
    assert fake.received == []


async def test_refused_before_any_connection() -> None:
    """Fail-closed even without a connection: refusal comes before the send."""
    ha = HAClient("http://127.0.0.1:9", VALID_TOKEN)
    with pytest.raises(HACommandNotAllowedError):
        await ha.send_command("call_service", domain="lock", service="unlock")


async def test_the_sign_in_revocation_is_its_own_method(fake_ha: tuple[FakeHA, str]) -> None:
    """ADR 084: the one write is not on the allowlist; only delete_refresh_token sends it,
    with exactly the id, and only the sign-in code calls it (negative tests, A4)."""
    fake, url = fake_ha
    async with HAClient(url, VALID_TOKEN) as ha:
        with pytest.raises(HACommandNotAllowedError):
            await ha.send_command("auth/delete_refresh_token", refresh_token_id="x")
        with pytest.raises(HACommandNotAllowedError):
            await ha.delete_refresh_token("")
        await ha.delete_refresh_token("abc")
    assert fake.received == [
        {"type": "auth/delete_refresh_token", "refresh_token_id": "abc", "id": 1}
    ]
    assert "auth/delete_refresh_token" not in READ_COMMANDS
    with pytest.raises(HACommandNotAllowedError):
        check_command({"type": "call_service"}, sign_in=True)
    with pytest.raises(HACommandNotAllowedError):
        check_command(
            {"type": "auth/delete_refresh_token", "refresh_token_id": "a", "x": 1}, sign_in=True
        )


@pytest.mark.parametrize(
    "message",
    [
        {"type": ["get_states"]},
        {"type": {"get_states": 1}},
        {"type": None},
        {"type": "subscribe_events", "event_type": ["state_changed"]},
    ],
)
def test_a_command_that_is_no_string_is_refused(message: dict[str, object]) -> None:
    with pytest.raises(HACommandNotAllowedError):
        check_command(message)


def test_refusal_is_a_permission_error_of_hacore() -> None:
    with pytest.raises(PermissionError):
        check_command({"type": "config/auth/create"})
    check_command({"type": "subscribe_events", "event_type": "state_changed"})
