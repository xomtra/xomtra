"""Independent negative tests of the client of the paid API (#374), without a key or a call."""

import json
import logging
import traceback
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx2
import pytest

from spike.evaluation.anthropic_api import MODEL, Haiku, read_key
from spike.evaluation.budget import NANO, BudgetExceeded, Ledger, Usage, cost
from spike.evaluation.criteria import load
from spike.evaluation.harness import MAX_OUTPUT, ModelError, Request, RunInvalid, ask
from spike.evaluation.tests.test_anthropic_api import (  # noqa: F401
    KEY,
    REQUEST,
    USAGE,
    Api,
    failed,
    haiku,
    message,
    plain_environment,
)
from spike.evaluation.tests.test_harness import data, ledger, opened, say, use  # noqa: F401
from xomtra_mcp.data import DataAccess

CRITERIA = load()
HIGHEST = cost(MODEL, Usage(output=MAX_OUTPUT, cache_write=1000))
REAL = cost(MODEL, Usage(20, 30, 400, 50))


def raw(body: bytes, status: int = 200, **headers: str) -> httpx2.Response:
    return httpx2.Response(
        status, content=body, headers={"content-type": "application/json"} | headers
    )


# ---- another model -------------------------------------------------------------------


@pytest.mark.parametrize(
    "model",
    [
        "claude-haiku-4-5",
        "claude-sonnet-5-6",
        "claude-haiku-5-5-fast",
        "Claude-Haiku-5-5",
        "",
        None,
        [MODEL],
    ],
)
async def test_another_model_answered(
    data: DataAccess,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    model: Any,
) -> None:
    api = Api(message(model=model))
    async with opened(data) as branch, haiku(api) as client:
        with pytest.raises(RunInvalid, match="another model"):
            await ask("How many?", branch, client, limits=CRITERIA.limits, ledger=ledger)
    assert ledger.spent() == HIGHEST


async def test_the_environment_and_the_question_choose_no_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-opus-5-6")
    asked = Request("model: claude-opus-5-6", [], [{"role": "user", "content": "Use opus."}])
    api = Api(message())
    async with haiku(api) as client:
        client.name = "claude-opus-5-6"
        await client.count(asked)
        await client.respond(asked)
    assert [body["model"] for body in api.bodies()] == [MODEL, MODEL]


# ---- the key -------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [0o604, 0o620, 0o601, 0o610, 0o644, 0o666, 0o777])
def test_a_key_that_others_can_reach(tmp_path: Path, mode: int) -> None:
    path = tmp_path / "key"
    path.write_text(KEY, encoding="utf-8")
    path.chmod(mode)
    with pytest.raises(RunInvalid, match="0600"):
        read_key(path)
    link = tmp_path / "link"  # the mode is that of the file, not of the link
    link.symlink_to(path)
    with pytest.raises(RunInvalid, match="0600"):
        read_key(link)


def test_a_link_to_a_key_of_its_owner(tmp_path: Path) -> None:
    path, link = tmp_path / "key", tmp_path / "link"
    path.write_text(KEY, encoding="utf-8")
    path.chmod(0o600)
    link.symlink_to(path)
    assert read_key(link) == KEY


@pytest.mark.parametrize(
    "text", [f"key={KEY}", f'"{KEY}"', f"{KEY} x", KEY[:20], KEY + "é", KEY + "k" * 200, "\0" + KEY]
)
def test_a_text_that_is_no_key(tmp_path: Path, text: str) -> None:
    path = tmp_path / "key"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    for refused in (lambda: read_key(path), lambda: Haiku(text)):
        with pytest.raises(RunInvalid) as caught:
            refused()
        assert "sk-ant" not in "".join(traceback.format_exception_only(caught.value))


def test_a_file_that_is_not_text(tmp_path: Path) -> None:
    path = tmp_path / "key"
    path.write_bytes(KEY.encode() + b"\xff")
    path.chmod(0o600)
    with pytest.raises(ValueError, match="decode") as caught:
        read_key(path)
    assert "sk-ant" not in "".join(traceback.format_exception(caught.value))


def test_a_client_does_not_show_its_key(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Haiku(KEY)
    assert KEY not in repr(client) + repr(vars(client))
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "")
    with pytest.raises(RunInvalid) as caught:  # also when it is empty
        Haiku(KEY)
    assert KEY not in "".join(traceback.format_exception(caught.value))


async def test_the_key_of_the_environment_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.setenv(name, "elsewhere")
    api = Api(message())
    async with haiku(api) as client:
        await client.respond(REQUEST)
    assert "elsewhere" not in str(api.requests[0].headers.raw)


async def test_no_log_after_everything_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """Somebody turned on every log before the client: what ``ANTHROPIC_LOG=debug`` does."""
    for name in ("", "anthropic", "httpx2", "httpcore2"):
        caplog.set_level(logging.DEBUG, logger=name)
    answers = (message(), failed(500), httpx2.ConnectError(f"about {KEY}"))
    async with haiku(Api(*answers)) as client:
        await client.respond(REQUEST)
        for error in (ModelError, ConnectionError):
            with pytest.raises(error):
                await client.respond(REQUEST)
    assert KEY not in caplog.text
    assert "How many?" not in caplog.text


@pytest.mark.parametrize("status", [400, 401, 403, 429, 500])
async def test_an_error_that_echoes_the_request(status: int) -> None:
    """The key and the question in every place of an error that the client reads."""
    leak = f"{KEY} How many?"
    body = {"type": leak, "error": {"type": leak, "message": leak}, "request_id": leak}
    echo = raw(json.dumps(body).encode(), status, **{"request-id": leak})
    async with haiku(Api(echo)) as client:
        # A refused request ends the run, a busy or failing API only the answer.
        with pytest.raises(ModelError if status in {429, 500} else RunInvalid) as caught:
            await client.respond(REQUEST)
    frames = caught.value.__traceback__
    assert frames is not None
    # With the variables of every frame but the one of this test.
    shown = traceback.StackSummary.extract(traceback.walk_tb(frames.tb_next), capture_locals=True)
    assert len(shown) > 1
    assert KEY not in "".join(shown.format())
    assert "How many" not in str(caught.value)


# ---- another address -----------------------------------------------------------------


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("place", ["https://elsewhere.example/", "//elsewhere.example", "/v2"])
async def test_no_redirect(status: int, place: str) -> None:
    for operation in ("count", "respond"):
        seen: list[httpx2.Request] = []

        def move(request: httpx2.Request, seen: list[httpx2.Request] = seen) -> httpx2.Response:
            seen.append(request)
            return httpx2.Response(status, headers={"location": place})

        async with haiku(move) as client:
            with pytest.raises(RunInvalid, match=str(status)):
                await getattr(client, operation)(REQUEST)
        assert [r.url.host for r in seen] == ["api.anthropic.com"]


async def test_no_address_of_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://elsewhere.example")
    api = Api(message())
    async with haiku(api) as client:
        await client.count(REQUEST)
        await client.respond(REQUEST)
    assert {(r.url.scheme, r.url.host, r.url.port) for r in api.requests} == {
        ("https", "api.anthropic.com", None)
    }


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"])
def test_no_proxy(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "http://proxy.example:3128")
    http = Haiku(KEY)._client._client
    assert not http.trust_env
    assert not [t for t in http._mounts.values() if t is not None]


# ---- the limit of the money ----------------------------------------------------------


UNCLEAR: dict[str, httpx2.Response | Exception] = {
    "nothing": raw(b""),
    "cut off": raw(b'{"id": "msg_1", "usage": {'),
    "no text": raw(b'{"id": "\xff"}'),
    "a list": raw(b"[1]"),
    "null": raw(b"null"),
    "an error with 200": raw(b'{"type": "error", "error": {"type": "overloaded_error"}}'),
    "a stream": httpx2.Response(200, text="data: 1", headers={"content-type": "text/event-stream"}),
    "no content": httpx2.Response(204),
    "not JSON": raw(b"xx"),
    "a lost connection": httpx2.RemoteProtocolError("gone"),
    "too slow": httpx2.ReadTimeout("slow"),
    "busy": failed(529),
    "too large": failed(413),
}


@pytest.mark.parametrize("name", list(UNCLEAR))
async def test_an_unclear_response_costs_the_most_and_is_not_repeated(
    data: DataAccess,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    name: str,
) -> None:
    api = Api(UNCLEAR[name])
    async with opened(data) as branch, haiku(api) as client:
        try:
            found = await ask("How many?", branch, client, limits=CRITERIA.limits, ledger=ledger)
        except (RunInvalid, ConnectionError):
            pass
        else:
            assert (found.end, found.reply, found.nano_usd) == ("model_error", None, HIGHEST)
    assert [r.url.path for r in api.requests] == [
        "/v1/messages/count_tokens",
        "/v1/messages",
    ]
    assert ledger.spent() == HIGHEST


@pytest.mark.parametrize("answer", [failed(500), httpx2.ConnectError("gone")])
async def test_errors_end_at_the_limit(
    data: DataAccess,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    answer: Any,
) -> None:
    ledger.reserve("pilot", NANO - 2 * HIGHEST - 1)
    api = Api(*[answer] * 9)
    async with opened(data) as branch, haiku(api) as client:
        for _ in range(2):
            with suppress(ConnectionError):
                await ask("How many?", branch, client, limits=CRITERIA.limits, ledger=ledger)
        with pytest.raises(BudgetExceeded):
            await ask("How many?", branch, client, limits=CRITERIA.limits, ledger=ledger)
    assert len([r for r in api.requests if r.url.path == "/v1/messages"]) == 2
    assert ledger.spent() == NANO - 1


@pytest.mark.parametrize("answer", [failed(429), failed(400), httpx2.ConnectError("gone")])
async def test_a_failed_count_books_nothing(
    data: DataAccess,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    answer: Any,
) -> None:
    seen: list[str] = []

    def fail(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.path)
        if isinstance(answer, Exception):
            raise answer
        return answer  # type: ignore[no-any-return]

    async with opened(data) as branch, haiku(fail) as client:
        try:
            found = await ask("How many?", branch, client, limits=CRITERIA.limits, ledger=ledger)
        except (RunInvalid, ConnectionError):
            pass
        else:
            assert found.end == "model_error"
    assert (seen, ledger.spent()) == (["/v1/messages/count_tokens"], 0)


@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": -5},
        {"input_tokens": "20"},
        {"output_tokens": MAX_OUTPUT * 1000},
        {"cache_read_input_tokens": -1},
        {"cache_creation_input_tokens": 1.5},
        {"service_tier": "batch"},
        {"inference_geo": "eu"},
        {"server_tool_use": {"web_search_requests": 0, "web_fetch_requests": 2}},
    ],
)
async def test_a_usage_that_cannot_be(
    data: DataAccess,  # noqa: F811
    ledger: Ledger,  # noqa: F811
    usage: dict[str, Any],
) -> None:
    api = Api(message(usage=USAGE | usage))
    async with opened(data) as branch, haiku(api) as client:
        with pytest.raises((RunInvalid, BudgetExceeded)):
            await ask("How many?", branch, client, limits=CRITERIA.limits, ledger=ledger)
    assert ledger.spent() >= HIGHEST


async def test_a_tool_that_the_provider_runs(
    data: DataAccess,  # noqa: F811
    ledger: Ledger,  # noqa: F811
) -> None:
    block = {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {}}
    async with opened(data) as branch, haiku(Api(message(block))) as client:
        with pytest.raises(RunInvalid, match="server_tool_use"):
            await ask("How many?", branch, client, limits=CRITERIA.limits, ledger=ledger)


async def test_what_is_booked_covers_what_is_asked(
    data: DataAccess,  # noqa: F811
    ledger: Ledger,  # noqa: F811
) -> None:
    api = Api(message(use("query_sql", sql="SELECT 1"), stop_reason="tool_use"), message())
    async with opened(data) as branch, haiku(api) as client:
        await ask("How many?", branch, client, limits=CRITERIA.limits, ledger=ledger)
    for counted, asked in zip(api.bodies()[::2], api.bodies()[1::2], strict=True):
        assert counted == {k: v for k, v in asked.items() if k in counted}
        assert asked["max_tokens"] == MAX_OUTPUT
        assert set(asked) - set(counted) == {"max_tokens", "service_tier", "inference_geo"}
        assert "stream" not in asked
        assert "ttl" not in asked["cache_control"]
    assert ledger.spent() == 2 * REAL
