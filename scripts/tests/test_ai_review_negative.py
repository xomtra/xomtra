"""Independent negative tests of the ai-review gate (ADR 104, point 1; ADR 105).

Written by a session other than the author of ``scripts/ai_review.py`` and without
reusing the helpers of ``test_pr_review.py``. Every case starts from the *requirement*
(a forbidden case must end in a refusal, i.e. exit status 1), not from the code:

* a missing, empty or rejected key (401/403, whatever the text) fails every PR,
* an answer outside the schema, a refusal, a cut-off answer, a rejected request and a
  finding of high severity fail every PR,
* an outage of the service (limit, 429, 5xx, timeout, no connection) lets an ordinary
  PR pass with a warning and fails a strict one: label ``security`` (any case),
  anything under ``.github/`` or ``scripts/`` (also renamed away), a file list that
  cannot be read or is incomplete,
* the workflow re-runs on label changes and runs the script of the base branch.

Cases marked ``xfail(strict=True)`` document gaps found while testing; they turn red
(XPASS) once the gap is closed, so the marker must then be removed.
"""

import importlib.util
import json
import re
import sys
import urllib.error
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
REPO = SCRIPTS.parent


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"neg_{name}", SCRIPTS / f"{name}.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ai = _load("ai_review")


# --- stand-ins for the SDK's errors (same class names and ``status_code`` as the SDK) ---


class APIStatusError(Exception):
    def __init__(self, status: int, message: str = "error") -> None:
        super().__init__(f"Error code: {status} - {message}")
        self.status_code = status


class APIConnectionError(Exception):
    pass


class APITimeoutError(APIConnectionError):
    pass


# --- a complete run of ``main()`` against a fake GitHub and a fake model ---------------

OK_ANSWER: dict[str, Any] = {
    "summary": "no finding of high severity",
    "verdict": "approve",
    "findings": [],
    "to_verify": [],
    "definition_of_done": [],
    "security_checklist": [],
    "model": "claude-haiku-5-5",
    "tokens": (1, 1),
}


def finding(severity: str = "high") -> dict[str, Any]:
    return {
        "severity": severity,
        "category": "security",
        "file": "a.py",
        "line": 3,
        "title": "t",
        "detail": "d",
    }


class Run:
    """The result of one ``main()``: exit status, posted comments, workflow commands."""

    def __init__(
        self, status: int, comments: list[str], out: str, crashed: BaseException | None = None
    ) -> None:
        self.crashed = crashed  # an uncaught exception ends the job with status 1 as well
        self.status = status
        self.comments = comments
        self.out = out


def drive(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    labels: tuple[str, ...] = ("analyzy",),
    files: list[Any] | Exception | None = None,
    model: Any = None,
    diff: str = "+x\n",
    key: str | None = "k",
    off: str | None = None,
    post_error: Exception | None = None,
    raw_files: Any = ...,
    real_review: bool = False,
) -> Run:
    """``model`` is an exception (raised by the review), a dict (the answer, run through
    the real ``parse`` as a JSON string) or None (a clean answer). ``files`` entries are
    names or API dicts."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("PR_NUMBER", "7")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("XOMTRA_REVIEW_OFF", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    if key is not None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    if off is not None:
        monkeypatch.setenv("XOMTRA_REVIEW_OFF", off)
    listing = ["docs/readme.md"] if files is None else files
    comments: list[str] = []

    def fake_github(  # noqa: PLR0911 - one branch per endpoint of the fake API
        method: str, path: str, body: Any = None, accept: str | None = None
    ) -> Any:
        if accept and "diff" in accept:
            return diff
        if "/files" in path:
            if raw_files is not ...:
                return raw_files
            if isinstance(listing, Exception):
                raise listing
            page = int(path.rsplit("page=", 1)[1])
            items = [f if isinstance(f, dict) else {"filename": f} for f in listing]
            return items[(page - 1) * 100 : page * 100]
        if "/comments" in path:
            if method == "GET":
                return []
            if post_error:
                raise post_error
            comments.append(body["body"])
            return None
        if "/check-runs?" in path:  # no earlier review of this commit
            return {"check_runs": []}
        return {
            "title": "t",
            "body": "",
            "labels": [{"name": n} for n in labels],
            "head": {"sha": "0123456789abcdef"},
        }

    def fake_review(_text: str) -> dict[str, Any]:
        if isinstance(model, Exception):
            raise model
        return ai.parse(json.dumps({**OK_ANSWER, **(model or {})}))

    monkeypatch.setattr(ai, "github", fake_github)
    if not real_review:
        monkeypatch.setattr(ai, "review", lambda text: {**OK_ANSWER, **fake_review(text)})
    try:
        return Run(ai.main(), comments, capsys.readouterr().out)
    except Exception as err:
        return Run(1, comments, capsys.readouterr().out, err)


# --- 1. always fails ------------------------------------------------------------------


@pytest.mark.parametrize("labels", [("analyzy",), ("security",), ()])
def test_a_finding_of_high_severity_fails(monkeypatch, capsys, labels) -> None:
    run = drive(monkeypatch, capsys, labels=labels, model={"findings": [finding("high")]})
    assert run.status == 1
    assert "high severity" in run.out


@pytest.mark.parametrize("severity", ["medium", "low"])
def test_lesser_findings_do_not_fail(monkeypatch, capsys, severity) -> None:
    assert drive(monkeypatch, capsys, model={"findings": [finding(severity)]}).status == 0


def test_a_high_finding_among_many_fails(monkeypatch, capsys) -> None:
    found = [finding("low")] * 20 + [finding("high")] + [finding("medium")] * 20
    assert drive(monkeypatch, capsys, model={"findings": found}).status == 1


@pytest.mark.parametrize("severity", ["High", "HIGH", " high", "high ", "critical", "", None, 1])
@pytest.mark.parametrize("labels", [("analyzy",), ("security",)])
def test_a_severity_the_gate_cannot_read_never_passes(monkeypatch, capsys, severity, labels):
    answer = {**FULL, "findings": [{**finding(), "severity": severity}]}
    with pytest.raises((ValueError, TypeError), match="outside the schema"):
        ai.parse(json.dumps(answer))
    run = drive(monkeypatch, capsys, labels=labels, model={"findings": answer["findings"]})
    assert run.status == 1
    assert "did not run" not in run.out


@pytest.mark.parametrize("key", [None, ""])
@pytest.mark.parametrize("labels", [("analyzy",), ("security",)])
def test_a_missing_key_fails_every_pr(monkeypatch, capsys, key, labels) -> None:
    run = drive(monkeypatch, capsys, labels=labels, key=key)
    assert run.status == 1
    assert "ANTHROPIC_API_KEY" in run.out
    assert not run.comments


LIMIT_TEXTS = [
    "Your credit balance is too low to access the Anthropic API",
    "You have reached your specified workspace API usage limits",
    "usage limit",
    "spend limit reached",
    "spending limit",
    "",
    "anything",
]


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("text", LIMIT_TEXTS)
@pytest.mark.parametrize("labels", [("analyzy",), ("security",), ()])
def test_a_rejected_key_fails_whatever_the_text_says(monkeypatch, capsys, status, text, labels):
    run = drive(monkeypatch, capsys, labels=labels, model=APIStatusError(status, text))
    assert run.status == 1
    assert "did not run" not in run.out
    assert not any("did not run" in c for c in run.comments)


@pytest.mark.parametrize(
    "err",
    [
        APIStatusError(400, "invalid request: messages.0: bad"),
        APIStatusError(400, "prompt is too long: 999999 tokens > 200000 maximum"),
        APIStatusError(404, "model: claude-x not found"),
        APIStatusError(413, "request_too_large"),
        APIStatusError(422, "unprocessable"),
        APIStatusError(409, "conflict"),
        RuntimeError("the model declined to review this pull request"),
        RuntimeError("the review was cut off (max_tokens)"),
        ValueError("the answer is outside the schema (missing findings)"),
        json.JSONDecodeError("Expecting value", "x", 0),
        KeyError("content"),
        StopIteration(),
        TypeError("x"),
    ],
    ids=lambda e: f"{type(e).__name__}:{str(e)[:30]}",
)
@pytest.mark.parametrize("labels", [("analyzy",), ("security",)])
def test_a_rejected_request_a_refusal_and_a_broken_answer_fail(monkeypatch, capsys, err, labels):
    run = drive(monkeypatch, capsys, labels=labels, model=err)
    assert run.status == 1
    assert not any("did not run" in c for c in run.comments)
    assert "::warning::AI review did not run" not in run.out


def test_a_diff_too_large_for_one_review_fails(monkeypatch, capsys) -> None:
    run = drive(monkeypatch, capsys, diff="x" * (ai.MAX_DIFF_CHARS + 1))
    assert run.status == 1
    assert "too large for one review" in run.out


# --- 2. an outage: ordinary PR passes with a warning ---------------------------------

OUTAGES = [
    APIStatusError(400, "Your credit balance is too low to access the Anthropic API"),
    APIStatusError(402, "credit balance"),
    APIStatusError(429, "You have reached your specified workspace API usage limits"),
    APIStatusError(429, "rate_limit_error"),
    APIStatusError(500, "api_error"),
    APIStatusError(502, "bad gateway"),
    APIStatusError(503, "unavailable"),
    APIStatusError(529, "Overloaded"),
]
# MD decided: a timeout or a lost connection fails every PR (a large diff could force one)
NO_ANSWER = [
    APIConnectionError("Connection error."),
    APITimeoutError("Request timed out."),
    TimeoutError("timed out"),
]
OUTAGE_IDS = [f"{type(e).__name__}:{getattr(e, 'status_code', '')}" for e in OUTAGES]


@pytest.mark.parametrize("err", OUTAGES, ids=OUTAGE_IDS)
def test_an_outage_passes_an_ordinary_pr_with_a_warning(monkeypatch, capsys, err) -> None:
    run = drive(
        monkeypatch, capsys, files=["docs/a.md", "packages/hacore/src/hacore/x.py"], model=err
    )
    assert run.status == 0
    assert "::warning::AI review did not run" in run.out
    assert run.comments
    assert "did not run" in run.comments[-1]


@pytest.mark.parametrize("err", NO_ANSWER, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("labels", [("analyzy",), ("security",), ()])
def test_a_timeout_or_a_lost_connection_fails_every_pr(monkeypatch, capsys, err, labels) -> None:
    run = drive(monkeypatch, capsys, labels=labels, model=err)
    assert run.status == 1
    assert "did not run" not in run.out
    assert not any("did not run" in c for c in run.comments)


@pytest.mark.parametrize("err", OUTAGES, ids=OUTAGE_IDS)
@pytest.mark.parametrize("label", ["security", "Security", "SECURITY"])
def test_an_outage_fails_a_security_pr(monkeypatch, capsys, err, label) -> None:
    run = drive(monkeypatch, capsys, labels=("analyzy", label, "infra"), model=err)
    assert run.status == 1
    assert "::error::AI review did not run" in run.out


@pytest.mark.parametrize(
    "name",
    [
        ".github/workflows/ci.yml",
        ".github/workflows/ai-review.yml",
        ".github/CODEOWNERS",
        ".github/dependabot.yml",
        "scripts/ai_review.py",
        "scripts/ai_review.py.lock",
        "scripts/pr_rules.py",
        "scripts/tests/test_pr_review.py",
        "scripts/new_helper.sh",
    ],
)
@pytest.mark.parametrize("how", ["modified", "added", "removed"])
def test_an_outage_fails_a_change_of_ci_or_scripts(monkeypatch, capsys, name, how) -> None:
    run = drive(
        monkeypatch,
        capsys,
        files=["docs/x.md", {"filename": name, "status": how}],
        model=APIStatusError(529, "Overloaded"),
    )
    assert run.status == 1


@pytest.mark.parametrize(
    "old",
    [
        ".github/workflows/ci.yml",
        ".github/workflows/ai-review.yml",
        ".github/CODEOWNERS",
        "scripts/ai_review.py",
        "scripts/pr_rules.py",
        "scripts/tests/test_pr_review.py",
    ],
)
@pytest.mark.parametrize(
    "new", ["docs/moved.txt", "tools/moved.py", "moved.yml", "x/.github/a.yml"]
)
def test_an_outage_fails_a_rename_out_of_ci_or_scripts(monkeypatch, capsys, old, new) -> None:
    """Moving the guard out of its directory must not look like an ordinary change."""
    run = drive(
        monkeypatch,
        capsys,
        files=[{"filename": new, "previous_filename": old, "status": "renamed"}],
        model=APIStatusError(500, "api_error"),
    )
    assert run.status == 1


@pytest.mark.parametrize("position", [0, 99, 100, 101, 250, 299])
def test_an_outage_finds_a_ci_file_anywhere_in_the_list(monkeypatch, capsys, position) -> None:
    files = [f"docs/{i}.md" for i in range(300)]
    files[position] = ".github/workflows/ci.yml"
    run = drive(monkeypatch, capsys, files=files, model=APIStatusError(529, "Overloaded"))
    assert run.status == 1


@pytest.mark.parametrize("count", [1, 99, 100, 199, 200, 2999])
def test_an_outage_passes_a_big_ordinary_pr_it_could_list(monkeypatch, capsys, count) -> None:
    files = [f"docs/{i}.md" for i in range(count)]
    run = drive(monkeypatch, capsys, files=files, model=APIStatusError(529, "Overloaded"))
    # a list that fills a page exactly must be followed to the next (empty) page
    assert run.status == 0


@pytest.mark.parametrize("count", [3000, 3001])
def test_an_outage_fails_when_the_api_cannot_list_every_file(monkeypatch, capsys, count) -> None:
    files = [f"docs/{i}.md" for i in range(count)]
    run = drive(monkeypatch, capsys, files=files, model=APIStatusError(529, "Overloaded"))
    assert run.status == 1


@pytest.mark.parametrize(
    "listing",
    [
        RuntimeError("github down"),
        urllib.error.URLError("no route"),
        urllib.error.HTTPError("u", 403, "rate limited", {}, None),  # type: ignore[arg-type]
        TimeoutError("slow"),
    ],
    ids=lambda x: type(x).__name__,
)
def test_an_outage_fails_when_the_file_list_cannot_be_read(monkeypatch, capsys, listing) -> None:
    run = drive(monkeypatch, capsys, files=listing, model=APIStatusError(529, "Overloaded"))
    assert run.status == 1


@pytest.mark.parametrize("garbage", [None, {"message": "Not Found"}, "oops", [None], [{}], [1]])
def test_an_outage_fails_when_the_file_list_is_garbage(monkeypatch, capsys, garbage) -> None:
    run = drive(monkeypatch, capsys, raw_files=garbage, model=APIStatusError(529, "Overloaded"))
    assert run.status == 1


def test_an_outage_passes_a_large_ordinary_diff(monkeypatch, capsys) -> None:
    """Recorded behaviour of the current head: size alone is not strict."""
    diff = "x" * 300_000
    assert drive(monkeypatch, capsys, diff=diff, model=APIStatusError(529, "x")).status == 0


# --- 3. posting the comment ------------------------------------------------------------


@pytest.mark.parametrize(
    "post_error",
    [
        urllib.error.HTTPError("u", 403, "forbidden", {}, None),  # type: ignore[arg-type]
        urllib.error.URLError("down"),
    ],
    ids=["HTTPError", "URLError"],
)
def test_a_comment_that_cannot_be_posted_does_not_turn_a_refusal_into_a_pass(
    monkeypatch, capsys, post_error
) -> None:
    high = drive(monkeypatch, capsys, model={"findings": [finding("high")]}, post_error=post_error)
    assert high.status == 1


@pytest.mark.parametrize(
    "post_error",
    [
        urllib.error.HTTPError("u", 403, "forbidden", {}, None),  # type: ignore[arg-type]
        urllib.error.URLError("down"),
    ],
    ids=["HTTPError", "URLError"],
)
def test_a_strict_pr_in_an_outage_fails_even_when_the_comment_cannot_be_posted(
    monkeypatch, capsys, post_error
) -> None:
    run = drive(
        monkeypatch,
        capsys,
        labels=("security",),
        model=APIStatusError(529, "Overloaded"),
        post_error=post_error,
    )
    assert run.status == 1


# Was a gap (xfail): main() caught only HTTPError when posting the comment.
def test_a_clean_review_whose_comment_cannot_be_posted_is_a_warning(monkeypatch, capsys) -> None:
    run = drive(monkeypatch, capsys, post_error=urllib.error.URLError("down"))
    assert run.crashed is None
    assert run.status == 0


# --- 4. the switch ---------------------------------------------------------------------


@pytest.mark.parametrize("off", ["", "false", "0", "no", "off", "yes", "1", "ture"])
def test_only_the_value_true_turns_the_review_off(monkeypatch, capsys, off) -> None:
    run = drive(monkeypatch, capsys, labels=("security",), key=None, off=off)
    assert run.status == 1


def test_the_value_true_turns_the_review_off_for_an_ordinary_pr_only(monkeypatch, capsys) -> None:
    """The contract of the switch (documented): it passes an ordinary PR with a notice; on
    a security PR it has no effect (MOST 6.4, ADR 134 point 7B; was: passes every PR)."""
    run = drive(monkeypatch, capsys, labels=("analyzy",), key=None, off="true")
    assert run.status == 0
    assert "off" in run.out.lower()
    run = drive(monkeypatch, capsys, labels=("security",), key=None, off="true")
    assert run.status == 1
    assert "does not apply" in run.out
    assert drive(monkeypatch, capsys, key=None, off=" TRUE ").status == 0


@pytest.mark.parametrize(("model", "status"), [(None, 0), ({"findings": [finding("high")]}, 1)])
def test_on_a_strict_pr_the_switch_has_no_effect_and_the_review_runs(
    monkeypatch, capsys, model, status
) -> None:
    """ADR 134 point 7B: with the switch set, a security PR is reviewed as without it, so
    a re-run passes once the model finds nothing of high severity."""
    run = drive(monkeypatch, capsys, labels=("security",), off="true", model=model)
    assert run.status == status
    assert "does not apply" in run.out
    assert run.comments  # the model's review was posted


# --- 5. the answer's schema ------------------------------------------------------------

FULL = {k: [] for k in ai.SCHEMA["required"]} | {"summary": "s", "verdict": "approve"}


def test_the_reference_answer_is_accepted() -> None:
    assert ai.parse(json.dumps(FULL)) == FULL


@pytest.mark.parametrize("key", ai.SCHEMA["required"])
def test_a_missing_required_key_is_refused(key) -> None:
    answer = {k: v for k, v in FULL.items() if k != key}
    with pytest.raises((ValueError, TypeError), match="outside the schema"):
        ai.parse(json.dumps(answer))


@pytest.mark.parametrize(
    "body",
    ["", "null", "[]", '"high"', "1", "true", "{", "{}", "not json", "<html>"],
)
def test_a_body_that_is_not_the_object_is_refused(body) -> None:
    with pytest.raises((ValueError, TypeError)):
        ai.parse(body)


@pytest.mark.parametrize(
    "change",
    [
        {"findings": None},
        {"findings": {}},
        {"findings": "none"},
        {"findings": [None]},
        {"findings": ["high"]},
        {"findings": [{}]},
        {"findings": [{"severity": ["high"]}]},
        {"findings": [{"severity": {"v": "high"}}]},
        {"verdict": "ship it"},
        {"verdict": None},
        {"verdict": ["approve"]},
        {"to_verify": None},
        {"definition_of_done": None},
        {"security_checklist": "yes"},
    ],
)
def test_a_wrong_type_or_value_is_refused(change) -> None:
    with pytest.raises((ValueError, TypeError), match="outside the schema"):
        ai.parse(json.dumps(FULL | change))


# Was a gap (xfail): parse() did not check the other finding keys.
@pytest.mark.parametrize("drop", ["file", "line", "title", "category", "detail"])
def test_a_finding_without_its_other_keys_is_refused_by_parse(drop) -> None:
    f = finding("high")
    del f[drop]
    with pytest.raises((ValueError, TypeError), match="outside the schema"):
        ai.parse(json.dumps(FULL | {"findings": [f]}))


@pytest.mark.parametrize("drop", ["file", "line", "title", "category", "detail"])
def test_a_high_finding_without_its_other_keys_still_fails_the_check(
    monkeypatch, capsys, drop
) -> None:
    """Even where parse() lets it through, main() must not end in a pass: a KeyError (a
    failed job), the high-severity line, or the refusal of parse() (the answer is
    outside the schema, which fails every PR)."""
    f = finding("high")
    del f[drop]
    run = drive(monkeypatch, capsys, model={"findings": [f]})
    assert run.status == 1
    assert (
        isinstance(run.crashed, KeyError)
        or "high severity" in run.out
        or "outside the schema" in run.out
    )


def test_doubts_in_to_verify_never_fail_the_check(monkeypatch, capsys) -> None:
    """Documented as advisory: it must not change the exit status either way."""
    run = drive(monkeypatch, capsys, model={"to_verify": ["maybe a hole in auth"]})
    assert run.status == 0
    assert "To verify" in run.comments[-1]


def test_a_verdict_of_request_changes_without_findings_does_not_fail(monkeypatch, capsys) -> None:
    """Recorded behaviour (not a requirement): the gate reads findings, not the verdict."""
    assert drive(monkeypatch, capsys, model={"verdict": "request_changes"}).status == 0


def _sdk_that_raises(monkeypatch: pytest.MonkeyPatch, err: Exception) -> None:
    """The real review() against a stand-in SDK whose stream raises ``err``."""
    import types

    class Client:
        def __init__(self, **_kw: Any) -> None:
            def stream(**_k: Any) -> Any:
                raise err

            self.beta = types.SimpleNamespace(messages=types.SimpleNamespace(stream=stream))

    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=Client))


@pytest.mark.parametrize(
    ("err", "status", "labels"),
    [
        (APIStatusError(529, "Overloaded"), 0, ("analyzy",)),
        (APIStatusError(529, "Overloaded"), 1, ("security",)),
        (APITimeoutError("t"), 1, ("analyzy",)),
        (APIStatusError(401, "invalid x-api-key"), 1, ("analyzy",)),
        (APIStatusError(403, "credit balance"), 1, ("analyzy",)),
        (APIStatusError(400, "invalid request"), 1, ("analyzy",)),
    ],
    ids=["529-ordinary", "529-security", "timeout-ordinary", "401", "403-limit-words", "400"],
)
def test_the_real_review_path_classifies_sdk_errors(monkeypatch, capsys, err, status, labels):
    """Through review() itself (not replaced), with the SDK's errors raised inside it."""
    _sdk_that_raises(monkeypatch, err)
    run = drive(monkeypatch, capsys, labels=labels, real_review=True)
    assert run.status == status
    assert ("did not run" in run.out) == (getattr(err, "status_code", 0) == 529)


# --- 6. the workflow -------------------------------------------------------------------

WORKFLOW = (REPO / ".github/workflows/ai-review.yml").read_text()


CODE = "\n".join(ln for ln in WORKFLOW.splitlines() if not ln.lstrip().startswith("#"))


def test_the_workflow_reviews_again_when_a_label_changes() -> None:
    line = next(ln for ln in CODE.splitlines() if re.search(r"^\s*types:", ln))
    events = {e.strip() for e in line.split("[", 1)[1].split("]", 1)[0].split(",")}
    assert events == {
        "opened",
        "synchronize",
        "reopened",
        "ready_for_review",
        "labeled",
        "unlabeled",
    }


def test_the_workflow_never_runs_code_or_secrets_of_the_pull_request() -> None:
    assert "pull_request_target" not in CODE
    assert "ref: ${{ github.event.pull_request.base.sha }}" in CODE
    assert "run: uv run --locked --script base/scripts/ai_review.py" in CODE
    assert "head.sha" not in CODE
    assert "head.ref" not in CODE
    assert "persist-credentials: false" in CODE


def test_the_key_goes_only_to_the_review_step() -> None:
    assert CODE.count("secrets.ANTHROPIC_API_KEY") == 1
    review_step = CODE[CODE.index("- name: Independent review") :]
    assert "ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}" in review_step


def test_the_workflow_fails_for_forks_and_without_a_reviewer_on_main() -> None:
    assert "if: github.event.pull_request.head.repo.full_name != github.repository" in CODE
    assert "if: hashFiles('base/scripts/ai_review.py') == ''" in CODE


def test_the_workflow_does_not_continue_on_error() -> None:
    assert "continue-on-error" not in CODE


# --- 7. gaps found while testing (xfail: they document, they do not hide) ---------------


# Was a gap (xfail): strict() read the label case-insensitively, prompt() did not.
def test_the_prompt_and_the_gate_read_the_label_the_same_way() -> None:
    pr = {"labels": [{"name": "Security"}], "title": "t", "body": "b"}
    assert "security_checklist, numbers 1-7" in ai.prompt(pr, "+x\n")
