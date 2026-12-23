"""Findings of the independent negative tests of #374, each fixed."""

from typing import Any

import httpx2
import pytest

from spike.evaluation.anthropic_api import MODEL, Haiku
from spike.evaluation.budget import Usage, cost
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
