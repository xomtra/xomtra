"""Claude Haiku over the Messages API, for the runs that cost money (ADR 138, part D).

One call is one HTTP request, so that every request has its own booking in the ledger. The
key comes from a file that only its owner can read. It is in no error, log or transcript.
Nothing here starts a run: that takes a key with a limit and the word of the maintainer.
"""

import logging
import os
import re
import stat
from collections.abc import Awaitable
from pathlib import Path
from typing import Any, Self

import anthropic

from spike.evaluation.budget import Usage
from spike.evaluation.harness import ANSWER_SECONDS, ModelError, Request, Response, RunInvalid

MODEL = "claude-haiku-5-5"  # the only one the maintainer allowed
EFFORT = "medium"
ADDRESS = "https://api.anthropic.com"
# Of a workspace ("api") or of a person ("usr"), which may be scoped to one workspace. A key for
# the whole organization has to name a workspace in a header; none is sent, so the API refuses it.
# The token of somebody who signed in and the key of an administrator are refused here.
KEY = re.compile(r"sk-ant-(?:api|usr)[0-9]{2}-[A-Za-z0-9_-]{20,200}")
HEADERS = "ANTHROPIC_CUSTOM_HEADERS"  # the SDK adds them whatever it is given, also a key
PASSING, SERVER_ERROR = {408, 429}, 500  # too slow, too many requests


def read_key(path: Path) -> str:
    """The key, if nobody else can read the file. No error says what is in it."""
    # Without waiting: a pipe at the path would hold the run until somebody writes to it.
    with open(os.open(path, os.O_RDONLY | os.O_NONBLOCK), encoding="utf-8") as file:
        mode = os.fstat(file.fileno()).st_mode
        if not stat.S_ISREG(mode) or mode & 0o077:
            raise RunInvalid("the file of the key must be a plain file with the mode 0600")
        key = file.read(1000).strip()
    if not KEY.fullmatch(key):
        raise RunInvalid("the file does not hold a key of the Messages API")
    return key


class Haiku:
    """A ``Model`` of the harness. A test gives a ``transport`` that answers in its place."""

    name = MODEL

    def __init__(self, key: str, transport: Any = None) -> None:
        if not KEY.fullmatch(key):
            raise RunInvalid("not a key of the Messages API")
        if HEADERS in os.environ:
            raise RunInvalid(f"unset {HEADERS} for this run")
        logging.getLogger("anthropic").setLevel(logging.WARNING)  # below are the texts sent
        # No proxy and no redirect: the key and the texts go to one address.
        given = {} if transport is None else {"transport": transport}
        direct = anthropic.DefaultAsyncHttpxClient(trust_env=False, follow_redirects=False, **given)
        self._client = anthropic.AsyncAnthropic(
            api_key=key,
            base_url=ADDRESS,
            http_client=direct,
            max_retries=0,  # a second request would have no booking
            timeout=ANSWER_SECONDS,
            open_telemetry=False,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._client.close()

    async def count(self, request: Request) -> int:
        """Free of charge (token counting in the docs, read 2026-12-23), so without a booking."""
        counted = await _sent(self._client.messages.count_tokens(**_prompt(request)))
        tokens = getattr(counted, "input_tokens", None)
        if type(tokens) is not int or tokens < 1:
            raise RunInvalid("the API did not count the prompt")
        return tokens

    async def respond(self, request: Request) -> Response:
        call = self._client.messages.create(
            **_prompt(request),
            max_tokens=request.max_output,
            service_tier="standard_only",
            inference_geo="global",  # another place has another price
        )
        message = await _sent(call)
        if not isinstance(message, anthropic.types.Message):  # the SDK hands on any text
            raise RunInvalid("no message of the API")
        try:
            answer = message.to_dict(mode="json", warnings=False)
        except (ValueError, RecursionError):  # nested too deep
            raise RunInvalid("a response that cannot be read") from None
        content = answer.get("content")
        if answer.get("model") != MODEL:
            raise RunInvalid("another model answered")
        if not isinstance(content, list) or not all(isinstance(b, dict) for b in content):
            raise RunInvalid("a response without content")
        return Response(content, _usage(answer.get("usage")), str(answer.get("stop_reason")))


def _prompt(request: Request) -> dict[str, Any]:
    """The same for the count and for the answer, or the count would be of something else."""
    return {
        "model": MODEL,
        "system": request.system,
        "tools": request.tools,
        "messages": request.messages,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": EFFORT},
        # The API puts it on the last block: the next request reads all of this one again.
        "cache_control": {"type": "ephemeral"},
    }


def _usage(usage: Any) -> Usage:
    """Only what the table of prices knows; anything else stays at the highest price."""
    if not isinstance(usage, dict):
        raise RunInvalid("a response without its usage")
    counts: dict[str, Any] = {
        "input": usage.get("input_tokens"),
        "output": usage.get("output_tokens"),
        "cache_read": usage.get("cache_read_input_tokens"),
        "cache_write": usage.get("cache_creation_input_tokens"),
    }
    if any(type(count) is not int for count in counts.values()):
        raise RunInvalid("a usage that is not complete, in whole tokens")
    # Without its parts it is not known how long the stored prompt is kept, and at what price.
    parts = usage.get("cache_creation") or {}
    minutes = {"ephemeral_5m_input_tokens": counts["cache_write"]} if counts["cache_write"] else {}
    wrong = {
        "a cache that is not of 5 minutes": not isinstance(parts, dict)
        or {name: count for name, count in parts.items() if count != 0} != minutes,
        "a tool of the provider": _used(usage.get("server_tool_use")),
        "another tier": usage.get("service_tier") not in (None, "standard"),
        "another speed": usage.get("speed") not in (None, "standard"),
        "another place": usage.get("inference_geo") not in (None, "global", "not_available"),
    }
    if found := [name for name, is_so in wrong.items() if is_so]:
        raise RunInvalid(f"a request with another price: {', '.join(found)}")
    return Usage(**counts)


def _used(tools: Any) -> bool:
    return tools is not None and (not isinstance(tools, dict) or any(tools.values()))


async def _sent[T](call: Awaitable[T]) -> T:
    """What the harness makes of an error. The original has the request, so it is not kept.

    A lost connection is an outage (one more try), an API that fails or is too slow gives a
    wrong answer (ADR 138, D). A refused request would be refused every time: the run stops.
    """
    error: Exception
    try:
        return await call
    except anthropic.APITimeoutError:
        error = ModelError("the API took too long")
    except anthropic.APIConnectionError:
        error = ConnectionError("no connection to the API")
    except anthropic.APIStatusError as err:
        text = f"the API answered {err.status_code}, request {_word(err.request_id)}"
        failed = err.status_code in PASSING or err.status_code >= SERVER_ERROR
        error = ModelError(text) if failed else RunInvalid(f"{text}, {_word(err.type)}")
    except (anthropic.AnthropicError, ValueError, TypeError, RecursionError) as err:
        error = RunInvalid(f"no response of the API: {type(err).__name__}")
    raise error


def _word(value: object) -> str:
    """An identifier of the API; anything longer or with other characters is left out."""
    return value if isinstance(value, str) and re.fullmatch(r"\w{1,64}", value) else "unknown"
