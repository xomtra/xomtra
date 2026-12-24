"""Asks a model one question with the tools of one branch and keeps what happened (ADR 138).

The harness is the only client: it gives the model the tools of the branch and nothing
else, runs the calls itself and stops when the server offers more than the branch may have.
It runs on synthetic data only. The way to real data (consent of the maintainer for the
source, frozen criteria) is not written yet.
"""

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources
from typing import Any, Literal, Protocol

import yaml
from fastmcp import Client
from fastmcp.exceptions import ToolError

from spike.evaluation.budget import Ledger, Phase, Usage, cost
from spike.evaluation.criteria import Limits
from spike.evaluation.questions import Reply, canonical, parse_reply
from xomtra_mcp.policy import Policy, RoleGrant

FILES = resources.files("spike.evaluation")
PROMPT = FILES.joinpath("prompt.txt").read_text("utf-8")
BRANCHES = FILES.joinpath("branches.yaml").read_text("utf-8")
MAX_OUTPUT = 4000  # tokens of one response, with its thinking
ANSWER_SECONDS = 300.0
ALWAYS_LISTED = "whoami"  # the server lists it for every role
ADMIN_TOOL = "ha_overview"  # in no branch
# The tool that names the views a role may read, and where in its answer they are.
LISTINGS = {"list_views": ("views", "name"), "describe_source": ("datasets", "view")}
REFUSAL = "not permitted view"  # how the server says that a role may not read a view
BLOCKS = {"text", "thinking", "redacted_thinking", "tool_use"}

type Block = dict[str, Any]
type End = Literal["answered", "shape", "tool_calls", "context", "timeout", "model_error"]


class RunInvalid(RuntimeError):  # noqa: N818 - reads better at the call site
    """The run stops and none of its results count."""


class ModelError(RuntimeError):
    """The API of the model gave no usable response: the answer counts as wrong."""


@dataclass(frozen=True)
class Request:
    """In the shape of the Messages API, without a key or an address."""

    system: str
    tools: list[Block]
    messages: list[Block]
    max_output: int = MAX_OUTPUT


@dataclass(frozen=True)
class Response:
    content: list[Block]
    usage: Usage
    stop: str  # the stop_reason of the API


class Model(Protocol):
    name: str

    async def count(self, request: Request) -> int:
        """Tokens of the prompt."""

    async def respond(self, request: Request) -> Response: ...


@dataclass(frozen=True)
class Transcript:
    end: End
    reply: Reply | None
    messages: list[Block]
    calls: int
    tokens: int  # of the longest prompt with its response
    nano_usd: int
    seconds: float


@dataclass
class _Run:
    messages: list[Block]
    calls: int = 0
    tokens: int = 0
    nano_usd: int = 0


def branches(text: str | None = None) -> dict[str, RoleGrant]:
    """The roles ``evaluation.<branch>`` by branch."""
    roles = Policy.parse(yaml.safe_load(text or BRANCHES)).roles
    return {name.removeprefix("evaluation."): grant for name, grant in roles.items()}


def sha(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


@dataclass(frozen=True)
class Branch:
    """A server checked against the role it should have."""

    client: Client[Any]
    grant: RoleGrant
    tools: list[Block]
    # What must be the same at the end of a run as at its start. ``ask`` answers one question
    # and does not compare it: whoever runs a set opens the branch again at the end.
    fingerprint: dict[str, str]

    @classmethod
    async def open(
        cls,
        client: Client[Any],
        grant: RoleGrant,
        known_views: frozenset[str],
        role: str | None = None,
    ) -> "Branch":
        """Refuses a server that offers another set of tools or a view too many.

        Also one where the caller has another role than ``role``: it can have the same tools
        and views and still be given more rows."""
        if "*" in grant.tools | grant.views:
            raise RunInvalid("a branch names its tools and views, never all of them")
        listed = {tool.name: tool for tool in await client.list_tools(cache_mode="bypass")}
        if not grant.tools <= set(listed) <= grant.tools | {ALWAYS_LISTED}:
            raise RunInvalid("the tools of the server are not those of the branch")
        tools = [
            {
                "name": name,
                "description": listed[name].description or "",
                "input_schema": listed[name].input_schema,
            }
            for name in sorted(grant.tools)
        ]
        # Also in the descriptions of parameters: a hint to what another branch has.
        foreign = branches()["A3"].tools | {ADMIN_TOOL} | known_views
        foreign -= grant.tools | grant.views
        for tool in tools:
            if named := foreign & set(re.findall(r"\w+", json.dumps(tool))):
                raise RunInvalid(f"{tool['name']} names a tool or view of others: {sorted(named)}")
        if role is not None:
            who = await _call(client, ALWAYS_LISTED, {})
            if who.get("roles") != [role]:
                raise RunInvalid("the role at the server is not that of the branch")
        listing = [name for name in LISTINGS if name in grant.tools]
        if len(listing) != 1:
            raise RunInvalid("a branch has one tool that names its views")
        views = _names(listing[0], await _call(client, listing[0], {}))
        if views != grant.views:
            raise RunInvalid("the views of the server are not those of the branch")
        for view in sorted(known_views | grant.views):
            if await _readable(client, view) != (view in grant.views):
                raise RunInvalid(f"what the server lets the branch read is wrong: {view}")
        fingerprint = {
            "role": str(role),
            "prompt": sha(PROMPT),
            "tools": sha(tools),
            "instructions": sha(client.instructions),
            "views": sha(sorted(views)),
        }
        return cls(client, grant, tools, fingerprint)


async def _tool(client: Client[Any], name: str, arguments: dict[str, Any]) -> Any:
    try:
        return await client.call_tool(name, arguments)
    except RuntimeError as err:
        if type(err) is not RuntimeError:  # a fault of the code, such as too deep a recursion
            raise
        # All the MCP client says when it has no session.
        raise ConnectionError(f"no session with the server: {err}") from err


async def _call(client: Client[Any], name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await _tool(client, name, arguments)
    if not isinstance(result.structured_content, dict):
        raise RunInvalid(f"{name} gave no structured result")
    return result.structured_content


def _names(tool: str, listed: dict[str, Any]) -> frozenset[str]:
    rows, name = LISTINGS[tool]
    try:
        return frozenset(row[name] for row in listed[rows])
    except (KeyError, TypeError) as err:
        raise RunInvalid(f"{tool} gave a list in another shape") from err


async def _readable(client: Client[Any], view: str) -> bool:
    """Any other error than a refusal (a limit, an outage) says nothing about the view."""
    try:
        await _tool(client, "query_sql", {"sql": f"SELECT 1 FROM {view} LIMIT 1"})  # noqa: S608
    except ToolError as err:
        if REFUSAL not in str(err):
            raise RunInvalid(f"the check of {view} failed: {err}") from err
        return False
    return True


async def _use(branch: Branch, block: Block) -> Block:
    """Runs one call of the model. Only a tool of the branch ever reaches the server.

    The server enforces the views for every tool. Only these two say what they read, so only
    they are checked a second time here.
    """
    name, arguments = str(block.get("name")), block.get("input")
    if name not in branch.grant.tools or not isinstance(arguments, dict):
        text, failed = "There is no such tool.", True
    else:
        try:
            result = await _call(branch.client, name, arguments)
        except ToolError as err:
            text, failed = str(err), True
        else:
            read: Any = ()
            if name in LISTINGS:
                read = _names(name, result)
            elif name == "query_sql":  # one that does not say what it read, read too much
                read = result.get("views", {None})
            if not set(read) <= branch.grant.views:
                raise RunInvalid("a query read a view the branch does not have")
            if name == "query_sql" and len(result.get("rows", ())) > branch.grant.max_rows:
                raise RunInvalid("a query gave more rows than the branch may have")
            text, failed = json.dumps(result, ensure_ascii=False), False
    return {
        "type": "tool_result",
        "tool_use_id": block.get("id"),
        "content": text,
        "is_error": failed,
    }


def _check(response: Response) -> None:
    """Before anything of a response is used."""
    for block in response.content:
        kind = block.get("type")
        if kind not in BLOCKS:  # such as a tool that the provider runs itself
            raise RunInvalid(f"the harness does not know a block of the type {kind!r}")
        if kind == "text" and not isinstance(block.get("text"), str):
            raise ModelError("a block of text without a text")
    if response.stop not in {"end_turn", "tool_use"}:  # cut off, or refused by the provider
        raise ModelError(f"the response stopped with {response.stop}")


async def _converse(  # noqa: PLR0917
    run: _Run, branch: Branch, model: Model, limits: Limits, ledger: Ledger, phase: Phase
) -> tuple[End, Reply | None]:
    while True:
        request = Request(PROMPT, branch.tools, list(run.messages))
        prompt = await model.count(request)
        if prompt + request.max_output > limits.context_tokens:
            return "context", None
        # The highest price: nothing from the cache, all of it stored, the longest answer.
        highest = cost(model.name, Usage(output=request.max_output, cache_write=prompt))
        number = ledger.reserve(phase, highest)
        run.nano_usd += highest  # what counts when the response never comes
        response = await model.respond(request)
        if not response.usage.possible:
            raise RunInvalid("a usage that cannot be: the highest price stays")
        price = cost(model.name, response.usage)
        ledger.settle(number, price)
        run.nano_usd += price - highest
        run.tokens = max(run.tokens, response.usage.prompt + response.usage.output)
        run.messages.append({"role": "assistant", "content": response.content})
        _check(response)
        uses = [b for b in response.content if b.get("type") == "tool_use"]
        if not uses:
            texts = [b["text"] for b in response.content if b.get("type") == "text"]
            reply = parse_reply("".join(texts))
            return ("answered" if reply else "shape"), reply
        if run.calls + len(uses) > limits.tool_calls:
            return "tool_calls", None
        run.calls += len(uses)
        results = [await _use(branch, block) for block in uses]
        run.messages.append({"role": "user", "content": results})


async def ask(
    question: str,
    branch: Branch,
    model: Model,
    *,
    limits: Limits,
    ledger: Ledger,
    phase: Phase = "pilot",
    seconds: float = ANSWER_SECONDS,
) -> Transcript:
    """One answer. A limit, a timeout and an error of the model end it without a reply."""
    run = _Run([{"role": "user", "content": question}])
    started = time.monotonic()
    end: End
    try:
        async with asyncio.timeout(seconds) as limit:
            end, reply = await _converse(run, branch, model, limits, ledger, phase)
    except TimeoutError:
        if not limit.expired():  # of the connection to the server, not of the answer
            raise
        end, reply = "timeout", None
    except ModelError:
        end, reply = "model_error", None
    spent = (run.calls, run.tokens, run.nano_usd, time.monotonic() - started)
    return Transcript(end, reply, run.messages, *spent)


class FakeModel:
    """Gives the responses of a script, one for each request, and keeps the requests."""

    name = "claude-haiku-5-5"  # for its price; nothing is called

    def __init__(self, script: Sequence[Sequence[Block] | Exception]) -> None:
        self._script = list(script)
        self.requests: list[Request] = []

    async def count(self, request: Request) -> int:
        return len(json.dumps([request.system, request.tools, request.messages])) // 4

    async def respond(self, request: Request) -> Response:
        self.requests.append(request)
        step = self._script.pop(0)
        if isinstance(step, Exception):
            raise step
        used = Usage(input=await self.count(request), output=len(json.dumps(list(step))) // 4)
        return Response(list(step), used, "end_turn")
