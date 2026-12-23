"""Findings of the independent negative tests of #374, each fixed."""

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import httpx2
import pytest

from spike.evaluation.anthropic_api import MODEL, Haiku
from spike.evaluation.budget import NANO, Ledger, Usage, cost
from spike.evaluation.criteria import load
from spike.evaluation.harness import RunInvalid
from spike.evaluation.tests.test_anthropic_api import (  # noqa: F401
    KEY,
    REQUEST,
    USAGE,
    Api,
    haiku,
    message,
    plain_environment,
)
from spike.evaluation.tests.test_anthropic_api_negative import raw


def refused(key: str, **http: Any) -> bool:
    try:
        Haiku(key, **http)
    except (RunInvalid, TypeError):
        return True
    return False


@pytest.mark.parametrize("kind", ["oat01", "ort01", "Admin01"])
def test_a_token_of_a_sign_in(kind: str) -> None:
    """Of a person, not of the workspace with the limit; it is sent as a bearer token."""
    assert refused(f"sk-ant-{kind}-" + "synthetic-" * 4)


@pytest.mark.parametrize("missing", ["cache_creation_input_tokens", "cache_read_input_tokens"])
async def test_a_usage_that_lost_a_part(missing: str) -> None:
    usage = {k: v for k, v in USAGE.items() if k != missing}
    async with haiku(Api(message(usage=usage))) as client:
        try:
            found = await client.respond(REQUEST)
        except RunInvalid:
            return
    assert cost(MODEL, found.usage) >= cost(MODEL, Usage(20, 30, 400, 50))


async def test_a_usage_that_does_not_add_up() -> None:
    usage = USAGE | {"cache_creation": {"ephemeral_5m_input_tokens": 5000}}
    async with haiku(Api(message(usage=usage))) as client:
        try:
            found = await client.respond(REQUEST)
        except RunInvalid:
            return
    assert found.usage.cache_write >= 5000


@pytest.mark.parametrize(
    "http",
    [
        {"proxy": "http://proxy.example:3128"},
        {"verify": False},
        {"mounts": {"https://": httpx2.MockTransport(lambda _: httpx2.Response(200))}},
    ],
)
def test_only_a_transport_can_be_given(http: dict[str, Any]) -> None:
    assert refused(KEY, **http)


@pytest.mark.parametrize(
    "usage",
    [{"cache_creation": "x"}, {"server_tool_use": [1]}, {"service_tier": ["priority"]}],
)
async def test_a_usage_of_another_shape(usage: dict[str, Any]) -> None:
    async with haiku(Api(message(usage=USAGE | usage))) as client:
        with pytest.raises(RunInvalid):
            await client.respond(REQUEST)


@pytest.mark.parametrize("body", [b"[1]", b"null", b'"text"'])
async def test_a_count_of_another_shape(body: bytes) -> None:
    async with haiku(lambda _: raw(body)) as client:
        with pytest.raises(RunInvalid):
            await client.count(REQUEST)


async def test_a_response_that_is_too_deep() -> None:
    async with haiku(Api(raw(b"[" * 200_000))) as client:
        with pytest.raises(RunInvalid):
            await client.respond(REQUEST)


async def test_the_input_of_a_tool_that_is_too_deep() -> None:
    deep: Any = {}
    for _ in range(900):
        deep = {"a": deep}
    call = {"type": "tool_use", "id": "t1", "name": "query_sql", "input": deep}
    async with haiku(Api(message(call, stop_reason="tool_use"))) as client:
        with pytest.raises(RunInvalid, match="cannot be read"):
            await client.respond(REQUEST)


def test_digits_of_another_script() -> None:
    assert refused("sk-ant-api\u0660\u0663-" + "synthetic-" * 4)


BUDGET = load().budget_usd


@pytest.mark.parametrize("how", ["rename", "write"])
@pytest.mark.parametrize("when", ["after the check", "after the booking"])
def test_a_copy_that_comes_during_a_booking_gets_no_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, when: str
) -> None:
    path = tmp_path / "ledger"
    ledger = Ledger.create(path, BUDGET)
    old = path.read_bytes()
    ledger.reserve("pilot", 9 * NANO // 10)
    sync, check, came = os.fsync, Ledger._check_mark, list[bool]()

    def back() -> None:
        if not came:
            came.append(True)
            target = path if how == "write" else tmp_path / "copy"
            target.write_bytes(old)
            target.replace(path)

    def synced(number: int) -> None:
        sync(number)
        back()

    def checked(self: Ledger) -> None:
        check(self)
        back()

    if when == "after the check":
        monkeypatch.setattr(Ledger, "_check_mark", checked)
    else:
        monkeypatch.setattr(os, "fsync", synced)
    ledger.reserve("pilot", 1)
    assert came
    monkeypatch.undo()
    with pytest.raises(ValueError, match="lost"):
        Ledger(path, BUDGET)


def test_an_empty_mark_fits_no_ledger(tmp_path: Path) -> None:
    path = tmp_path / "ledger"
    Ledger.create(path, BUDGET).reserve("pilot", 7)
    empty = {"bytes": 0, "sha256": hashlib.sha256(b"").hexdigest()}
    (tmp_path / "ledger.mark").write_text(json.dumps(empty), encoding="utf-8")
    with pytest.raises(ValueError, match="lost"):
        Ledger(path, BUDGET)


def test_a_booking_without_the_end_of_its_line_is_damage(tmp_path: Path) -> None:
    path = tmp_path / "ledger"
    Ledger.create(path, BUDGET)
    with path.open("ab") as file:
        file.write(b'{"id": 0, "phase": "pilot", "nano_usd": 7}')
    with pytest.raises(ValueError, match="half a line"):
        Ledger(path, BUDGET)
