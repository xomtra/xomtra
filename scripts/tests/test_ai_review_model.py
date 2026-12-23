"""Only Claude Haiku reviews in CI, and the public log says what a run cost and why the API
refused it without the text of the error."""

import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ai_review_model", SCRIPTS / "ai_review.py")
assert spec
assert spec.loader
ai = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ai)

GOOD = json.dumps({k: [] for k in ai.SCHEMA["required"]} | {"summary": "s", "verdict": "approve"})
SECRETS = (
    "6f1c2a9e-1111-2222-3333-444455556666",
    "wrkspc_01Abc",
    "sk-ant-api03-xyz",
    "req_011C",
    "Acme",
)
ORG, WORKSPACE, KEY, REQUEST, NAME = SECRETS


class Api:
    """A stand-in for the SDK: keeps the requests, answers as the named model."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, model: str | None = None) -> None:
        self.requests: list[dict[str, Any]] = []
        self.model, self.stop, self.tokens = model, "end_turn", (1200, 3400)
        client = types.SimpleNamespace(
            beta=types.SimpleNamespace(messages=types.SimpleNamespace(stream=self.stream))
        )
        sdk = types.SimpleNamespace(Anthropic=lambda **_kw: client)
        monkeypatch.setitem(sys.modules, "anthropic", sdk)

    def stream(self, **request: Any) -> "Api":
        self.requests.append(request)
        return self

    def __enter__(self) -> "Api":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def get_final_message(self) -> Any:
        return types.SimpleNamespace(
            stop_reason=self.stop,
            content=[types.SimpleNamespace(type="text", text=GOOD)],
            model=self.model or self.requests[-1]["model"],
            usage=types.SimpleNamespace(input_tokens=self.tokens[0], output_tokens=self.tokens[1]),
        )


class ApiError(Exception):
    def __init__(self, status: int, message: str, kind: str = "invalid_request_error") -> None:
        super().__init__(f"Error code: {status} - {message}")
        self.status_code = status
        self.body = {"type": "error", "error": {"type": kind, "message": message}}


@pytest.mark.parametrize(
    "model",
    [
        "claude-opus-5-6",
        "claude-sonnet-5-6",
        "claude-fable-5-2",
        "Claude-Haiku-5-5",
        "claude-haiku",
        "claude-haiku-5-5 ",
        "claude-haiku-5-5\n",
        "claude-haiku-5-5,claude-opus-5-6",
        "x-claude-haiku-5-5",
    ],
)
def test_another_model_is_refused_before_a_request(
    monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    api = Api(monkeypatch)
    monkeypatch.setenv("XOMTRA_REVIEW_MODEL", model)
    with pytest.raises(ValueError, match="not a Claude Haiku model") as err:
        ai.review("x")
    assert not api.requests
    assert ai.unavailable(err.value) is None  # fails every PR, never "passes with a warning"


@pytest.mark.parametrize(
    "model", ["", "claude-haiku-5-5", "claude-haiku-6", "claude-haiku-5-5-20261015"]
)
def test_haiku_reviews_without_a_fallback(monkeypatch: pytest.MonkeyPatch, model: str) -> None:
    api = Api(monkeypatch)
    monkeypatch.setenv("XOMTRA_REVIEW_MODEL", model)
    assert ai.review("x")["tokens"] == (1200, 3400)
    (request,) = api.requests
    assert request["model"] == (model or ai.DEFAULT_MODEL)
    assert not {"fallbacks", "betas"} & set(request)


def test_an_answer_of_another_model_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XOMTRA_REVIEW_MODEL", raising=False)
    Api(monkeypatch, model="claude-opus-5-6")
    with pytest.raises(RuntimeError, match="other than Claude Haiku"):
        ai.review("x")


@pytest.mark.parametrize("stop", ["end_turn", "max_tokens", "refusal"])
def test_the_log_has_the_tokens_of_every_answer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stop: str
) -> None:
    monkeypatch.delenv("XOMTRA_REVIEW_MODEL", raising=False)
    api = Api(monkeypatch)
    api.stop = stop
    if stop == "end_turn":
        ai.review("x")
    else:
        with pytest.raises(RuntimeError):
            ai.review("x")
    out = capsys.readouterr().out
    assert "claude-haiku-5-5, 1,200 input and 3,400 output tokens (about $0.002)" in out


def test_a_long_prompt_costs_five_times_as_much() -> None:
    def cost(tokens: int) -> str:
        return ai.cost({"model": "claude-haiku-5-5", "tokens": (tokens, 100_000)})

    assert "$0.060" in cost(100_000)
    assert "$0.300" in cost(100_001)


@pytest.mark.parametrize(
    ("status", "text", "expected"),
    [
        (400, "Your credit balance is too low", "credit balance"),
        (
            400,
            f"You have reached the usage limits of workspace {WORKSPACE}",
            "usage limit, workspace",
        ),
        (429, f"organization {ORG} ({NAME}) is over its rate limit", "organization, rate limit"),
        (401, f"invalid api key {KEY}, request {REQUEST}", "api key"),
        (400, f"something else about {NAME}", "nothing known"),
    ],
)
def test_the_log_names_the_cause_and_never_the_text(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    text: str,
    expected: str,
) -> None:
    posted: list[str] = []
    monkeypatch.setattr(ai, "strict", lambda *_a: "it has the label security")
    monkeypatch.setattr(ai, "post", lambda _r, _n, body: posted.append(body))
    pr = {"head": {"sha": "a" * 40}, "labels": []}
    assert ai.failed("o/r", 1, pr, ApiError(status, text)) == 1
    out = capsys.readouterr().out
    assert f"API error: HTTP {status}, invalid_request_error, text mentions: {expected}\n" in out
    assert not [s for s in SECRETS if s in out + "".join(posted)]


@pytest.mark.parametrize(
    "body", [None, "text", {}, {"error": "x"}, {"error": {"type": f"x {ORG}"}}]
)
def test_an_unknown_body_of_an_error_is_not_shown(body: Any) -> None:
    err = ApiError(500, "")
    err.body = body
    assert ai.cause(err) == "HTTP 500, unknown type, text mentions: nothing known"


def test_an_error_of_the_sdk_without_a_status_is_not_shown(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An error within the stream or a lost connection: fails, and its text stays out."""
    monkeypatch.setattr(ai, "post", lambda *_a: pytest.fail("not an outage"))
    sdk_error = type("APIError", (Exception,), {"__module__": "anthropic._exceptions"})
    pr = {"head": {"sha": "a" * 40}, "labels": []}
    assert ai.failed("o/r", 1, pr, sdk_error(f"usage limit of organization {ORG} ({NAME})")) == 1
    out = capsys.readouterr().out
    assert "no HTTP status, unknown type, text mentions: usage limit, organization\n" in out
    assert not [s for s in SECRETS if s in out]


def test_an_error_of_the_script_keeps_its_text(capsys: pytest.CaptureFixture[str]) -> None:
    pr = {"head": {"sha": "a" * 40}, "labels": []}
    assert ai.failed("o/r", 1, pr, RuntimeError("the review was cut off (max_tokens)")) == 1
    assert "cut off (max_tokens)" in capsys.readouterr().out


@pytest.mark.parametrize(("status", "text"), [(400, "usage limit"), (429, "slow"), (529, "busy")])
def test_an_outage_still_passes_an_ordinary_pr(
    monkeypatch: pytest.MonkeyPatch, status: int, text: str
) -> None:
    monkeypatch.setattr(ai, "strict", lambda *_a: None)
    monkeypatch.setattr(ai, "post", lambda *_a: None)
    monkeypatch.setattr(ai, "github", lambda *_a: {"check_runs": []})  # no earlier review
    pr = {"head": {"sha": "a" * 40}, "labels": []}
    assert ai.failed("o/r", 1, pr, ApiError(status, text)) == 0
