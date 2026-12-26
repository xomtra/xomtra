"""The client of the paid API with answers written here: no request leaves the process."""

import json
import logging
import os
import re
import subprocess
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest

from spike.evaluation.anthropic_api import MODEL, Haiku, read_key
from spike.evaluation.budget import PRICES, Ledger, Usage, cost
from spike.evaluation.criteria import load
from spike.evaluation.harness import MAX_OUTPUT, ModelError, Request, RunInvalid, ask
from spike.evaluation.tests.test_harness import data, ledger, opened, say, use  # noqa: F401
from xomtra_mcp.data import DataAccess

KEY = "sk-ant-api03-" + "synthetic-" * 4
CRITERIA = load()
REQUEST = Request("Be brief.", [], [{"role": "user", "content": "How many?"}])
USAGE = {
    "input_tokens": 20,
    "output_tokens": 30,
    "cache_read_input_tokens": 400,
    "cache_creation_input_tokens": 50,
    "cache_creation": {"ephemeral_5m_input_tokens": 50, "ephemeral_1h_input_tokens": 0},
    "service_tier": "standard",
    "inference_geo": "global",
}
THOUGHT = {"type": "thinking", "thinking": "", "signature": "c2lnbmVk"}
ELSEWHERE = {"location": "https://elsewhere.example"}
type Handler = Callable[[httpx2.Request], httpx2.Response]


def message(*content: dict[str, Any], **changed: Any) -> dict[str, Any]:
    plain = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": list(content) or [say('{"number": 1}')],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": USAGE,
    }
    return plain | changed


class Api:
    """Counts 1000 tokens and gives its answers in turn; keeps what it was sent."""

    def __init__(self, *answers: dict[str, Any] | httpx2.Response | Exception) -> None:
        self._answers = list(answers)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if request.url.path.endswith("count_tokens"):
            return httpx2.Response(200, json={"input_tokens": 1000})
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, httpx2.Response) else httpx2.Response(200, json=answer)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


def haiku(api: Handler) -> Haiku:
    return Haiku(KEY, transport=httpx2.MockTransport(api))


@pytest.fixture(autouse=True)
def plain_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)


async def test_what_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://elsewhere.example")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "another")
    api = Api(message())
    async with haiku(api) as model:
        assert await model.count(REQUEST) == 1000
        await model.respond(REQUEST)
    counted, asked = api.requests
    assert str(counted.url) == "https://api.anthropic.com/v1/messages/count_tokens"
    assert str(asked.url) == "https://api.anthropic.com/v1/messages"
    assert asked.headers["authorization"] == f"Bearer {KEY}"
    assert "x-api-key" not in asked.headers
    prompt, body = api.bodies()
    assert body == prompt | {
        "max_tokens": MAX_OUTPUT,
        "service_tier": "standard_only",
        "inference_geo": "global",
    }
    assert body["model"] == CRITERIA.model.id
    assert body["output_config"] == {"effort": CRITERIA.model.effort}
    assert body["cache_control"] == {"type": "ephemeral"}
    assert set(PRICES) == {MODEL}


async def test_a_response_with_its_usage() -> None:
    call = use("query_sql", sql="SELECT 1")
    async with haiku(Api(message(THOUGHT, call, stop_reason="tool_use"))) as model:
        response = await model.respond(REQUEST)
    assert response.content == [THOUGHT, call]
    assert response.usage == Usage(input=20, output=30, cache_read=400, cache_write=50)
    assert response.stop == "tool_use"


async def test_an_answer_with_a_tool(data: DataAccess, ledger: Ledger) -> None:  # noqa: F811
    call = use("query_sql", sql="SELECT 1 AS n")
    api = Api(message(THOUGHT, call, stop_reason="tool_use"), message())
    async with opened(data) as branch, haiku(api) as model:
        found = await ask("How many?", branch, model, limits=CRITERIA.limits, ledger=ledger)
    assert (found.end, found.calls) == ("answered", 1)
    assert ledger.spent() == 2 * cost(MODEL, Usage(20, 30, 400, 50)) == found.nano_usd
    # What the model thought goes back unchanged, and the cache fits: only the end is new.
    first, second = api.bodies()[1::2]
    assert second["messages"][: len(first["messages"])] == first["messages"]
    assert second["messages"][1]["content"] == [THOUGHT, call]
    assert second["messages"][2]["content"][0]["tool_use_id"] == call["id"]
    assert KEY not in repr(found)


@pytest.mark.parametrize("stop", ["max_tokens", "refusal", "pause_turn", None])
async def test_a_response_that_was_cut_off(
    data: DataAccess,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    stop: str | None,
) -> None:
    async with opened(data) as branch, haiku(Api(message(stop_reason=stop))) as model:
        found = await ask("How many?", branch, model, limits=CRITERIA.limits, ledger=ledger)
    assert (found.end, found.reply) == ("model_error", None)
    assert ledger.spent() == cost(MODEL, Usage(20, 30, 400, 50))


def failed(status: int, kind: str = "some_error") -> httpx2.Response:
    error = {"type": kind, "message": f"about {KEY}"}
    headers = {"request-id": "req_1", "retry-after": "0", "x-should-retry": "true"}
    return httpx2.Response(status, json={"type": "error", "error": error}, headers=headers)


@pytest.mark.parametrize(
    ("answer", "error", "text"),
    [
        (failed(429), ModelError, "429, request req_1"),
        (failed(500), ModelError, "500"),
        (failed(529), ModelError, "529"),
        (failed(400, "billing_error"), RunInvalid, "400, request req_1, billing_error"),
        (failed(401), RunInvalid, "401"),
        (failed(404), RunInvalid, "404"),
        (failed(400, f"about {KEY}"), RunInvalid, "unknown"),
        (
            httpx2.Response(307, headers=ELSEWHERE),
            RunInvalid,
            "307",
        ),
        (httpx2.ConnectError(f"about {KEY}"), ConnectionError, "no connection"),
        (httpx2.ReadTimeout(f"about {KEY}"), ModelError, "too long"),
        (httpx2.Response(200, text="<html>"), RunInvalid, "no message"),
    ],
)
async def test_errors_are_one_request_and_name_no_key(
    answer: httpx2.Response | Exception,
    error: type[Exception],
    text: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    api = Api(answer)
    async with haiku(api) as model:
        with pytest.raises(error, match=text) as caught:
            await model.respond(REQUEST)
    assert len(api.requests) == 1
    assert caught.value.__context__ is None
    assert KEY not in "".join(traceback.format_exception(caught.value))
    assert not [r for r in caplog.records if KEY in r.getMessage()]
    assert "How many?" not in caplog.text


@pytest.mark.parametrize(
    "changed",
    [
        {"model": "claude-opus-5-6"},
        {"content": None},
        {"content": ["text"]},
        {"usage": None},
        {"usage": USAGE | {"output_tokens": None}},
        {"usage": USAGE | {"input_tokens": 1.5}},
        {"usage": USAGE | {"service_tier": "priority"}},
        {"usage": USAGE | {"speed": "fast"}},
        {"usage": USAGE | {"inference_geo": "us"}},
        {"usage": USAGE | {"server_tool_use": {"web_search_requests": 1}}},
        {"usage": USAGE | {"cache_creation": {"ephemeral_1h_input_tokens": 50}}},
    ],
)
async def test_a_response_with_another_price_stops_the_run(
    data: DataAccess,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    changed: dict[str, Any],
) -> None:
    async with opened(data) as branch, haiku(Api(message(**changed))) as model:
        with pytest.raises(RunInvalid):
            await ask("How many?", branch, model, limits=CRITERIA.limits, ledger=ledger)
    assert ledger.spent() == cost(MODEL, Usage(output=MAX_OUTPUT, cache_write=1000))


@pytest.mark.parametrize("counted", [{}, {"input_tokens": 0}, {"input_tokens": "9"}])
async def test_a_prompt_that_was_not_counted(counted: dict[str, Any]) -> None:
    async with haiku(lambda _: httpx2.Response(200, json=counted)) as model:
        with pytest.raises(RunInvalid):
            await model.count(REQUEST)


def test_no_proxy_of_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    http = Haiku(KEY)._client._client
    assert not http.follow_redirects
    assert not [t for t in http._mounts.values() if t is not None]


def test_headers_of_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "authorization: another")
    with pytest.raises(RunInvalid, match="ANTHROPIC_CUSTOM_HEADERS"):
        Haiku(KEY)


async def test_the_key_of_a_person_names_no_workspace() -> None:
    """The API refuses such a request with a key that is not scoped to one workspace."""
    seen: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"input_tokens": 7})

    async with Haiku(KEY.replace("api03", "usr01"), httpx2.MockTransport(answer)) as model:
        assert await model.count(REQUEST) == 7
    assert "usr01" in str(sorted(seen[0].headers.items()))
    assert "anthropic-workspace-id" not in seen[0].headers


def test_the_file_of_the_key(tmp_path: Path) -> None:
    path = tmp_path / "key"
    path.write_text(KEY + "\n", encoding="utf-8")
    path.chmod(0o600)
    assert read_key(path) == KEY
    path.chmod(0o640)
    with pytest.raises(RunInvalid, match="0600"):
        read_key(path)
    path.chmod(0o600)
    for text in ("", "sk-ant-short", f"{KEY}\n{KEY}", KEY.replace("api03", "admin01")):
        path.write_text(text, encoding="utf-8")
        with pytest.raises(RunInvalid) as caught:
            read_key(path)
        assert "sk-ant" not in str(caught.value)


def test_a_pipe_in_place_of_the_key_does_not_hold_the_run(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "key", 0o600)
    with pytest.raises(RunInvalid, match="plain file"):
        read_key(tmp_path / "key")


def test_nothing_else_has_the_client_or_the_key() -> None:
    """A new way to the paid API or to its key has to be written here, for a review.

    ``scripts/ai_review.py`` has a client and a key of its own, a secret of the CI.
    """
    root = Path(__file__).parents[3]
    listed = subprocess.run(
        ["git", "ls-files", "*.py"],  # noqa: S607
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    files = {
        name: (root / name).read_text(encoding="utf-8")
        for name in listed.stdout.splitlines()
        if "/tests/" not in name and (root / name).exists()
    }
    sdk = re.compile(r"^\s*(import|from) anthropic\b|api\.anthropic\.com", re.MULTILINE)
    mine = re.compile(r"\b(anthropic_api|read_key)\b")
    client = "spike/evaluation/anthropic_api.py"
    assert len(files) > 100
    assert {name for name, text in files.items() if sdk.search(text)} == {
        client,
        "scripts/ai_review.py",
    }
    assert {name for name, text in files.items() if mine.search(text)} == {
        client,
        "spike/evaluation/measure.py",
        "spike/evaluation/pilot.py",
    }
