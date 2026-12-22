"""Independent negative tests: `release.py prepare` without a verified green CI of `main`
(ADR 134 point 2E, docs/releasing.md "Green CI of `main`"; MOST 14.1 and 17.11).

Written by another session than the change, without the helpers of its tests. The command
runs with its real `prepare` in a real git repository and talks HTTP to a local server in
place of the GitHub API. A refusal is the intended message, exit status 1 and not one
changed byte. Known gaps are strict xfails that name their finding.

`mutate_release_green_main.py` checks that these tests catch deliberate errors.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest

REPO = Path(__file__).resolve().parents[2]
RELEASE = REPO / "scripts" / "release.py"
CI = ".github/workflows/ci.yml"
ACTIONS = 15368
OTHER = "0123456789abcdef0123456789abcdef01234567"
RUN_URL = "https://github.com/xomtra/xomtra/actions/runs/{}"
TOKEN = "not-a-real-token-7f3a"
VERSION = "9.9.9-rc.1"
JOBS = (
    "lint",
    "test",
    "trivy",
    "build",
    "contract (HA current)",
    "upgrade (compose)",
    "publish (xomtra-mcp)",
    "publish (xomtra-ingest)",
)
REQUIRED = ("lint", "test", "trivy", "build", "contract (HA current)", "upgrade (compose)")
PR_ONLY = ("ai-review", "leak-scan", "pr-rules")
ENDPOINTS = {
    "tip": "/git/ref/heads/main",
    "runs": "/actions/runs",
    "jobs": "/actions/runs/10/jobs",
    "rules": "/rules/branches/main",
}


def load(path: Path) -> ModuleType:
    name = "release_green_main_negative"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look the module up
    spec.loader.exec_module(module)
    return module


def git(tree: Path, *args: str) -> str:
    settings = ("user.name=t", "user.email=t@example.com", "commit.gpgsign=false")
    options = [part for setting in settings for part in ("-c", setting)]
    done = subprocess.run(  # noqa: S603 - fixed command, own temporary tree
        ["git", *options, *args],  # noqa: S607
        cwd=tree,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


# --- the API -------------------------------------------------------------------------


@dataclass
class Reply:
    """A raw answer in place of the regular one."""

    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    length: int | None = None  # a wrong Content-Length: the connection breaks off


@dataclass
class Api:
    tip: str
    runs: list[Any] = field(default_factory=list)
    jobs: dict[int, list[Any]] = field(default_factory=dict)
    rules: list[Any] = field(default_factory=list)
    totals: dict[str, int] = field(default_factory=dict)
    # endpoint -> answer; (endpoint, page) for one page only
    replies: dict[str | tuple[str, int], Reply] = field(default_factory=dict)
    seen: list[tuple[str, dict[str, str], str | None]] = field(default_factory=list)
    page_size: int = 100

    def answer(self, target: str, authorization: str | None) -> Reply:
        url = urlsplit(target)
        query = dict(parse_qsl(url.query))
        self.seen.append((url.path, query, authorization))
        page = int(query.get("page", "1"))
        name = next((n for n, path in ENDPOINTS.items() if url.path == path), url.path)
        reply = self.replies.get((name, page)) or self.replies.get(name)
        if reply:
            return reply
        size = min(int(query.get("per_page", "30")), self.page_size)

        def part(items: list[Any]) -> list[Any]:
            return items[(page - 1) * size : page * size]

        body: Any
        if name == "tip":
            body = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.tip}}
        elif name == "runs":
            # The filters of the query are not applied: the command has to check the runs.
            body = {
                "total_count": self.totals.get("runs", len(self.runs)),
                "workflow_runs": part(self.runs),
            }
        elif name == "rules":
            body = part(self.rules)
        elif url.path.startswith("/actions/runs/") and url.path.endswith("/jobs"):
            jobs = self.jobs.get(int(url.path.split("/")[3]), [])
            body = {"total_count": self.totals.get("jobs", len(jobs)), "jobs": part(jobs)}
        else:
            return Reply(404, b'{"message": "Not Found"}')
        return Reply(body=json.dumps(body).encode())


class Handler(BaseHTTPRequestHandler):
    server: Server

    def do_GET(self) -> None:
        reply = self.server.answer(self.path, self.headers.get("Authorization"))
        self.send_response(reply.status)
        for name, value in reply.headers.items():
            self.send_header(name, value)
        length = len(reply.body) if reply.length is None else reply.length
        self.send_header("Content-Length", str(length))
        self.end_headers()
        self.wfile.write(reply.body)

    def log_message(self, format: str, *args: Any) -> None:
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    answer: Callable[[str, str | None], Reply]

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A client that gave up is part of the tests; keep it out of the captured stderr."""

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


def serve() -> Iterator[Server]:
    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture(scope="module")
def server() -> Iterator[Server]:
    yield from serve()


@pytest.fixture(scope="module")
def elsewhere() -> Iterator[Server]:
    """Another host than the API."""
    yield from serve()


# --- the repository and the command ---------------------------------------------------


@dataclass
class World:
    tree: Path
    api: Api
    release: ModuleType
    capsys: pytest.CaptureFixture[str]
    head: str
    parent: str

    def run(self, version: str = VERSION, lock: bool = False) -> tuple[int, str, str]:
        try:
            status = self.release.main(["prepare", version, *([] if lock else ["--no-lock"])])
        except Exception as err:
            raise AssertionError(f"crashed, no deliberate refusal: {err!r}") from err
        out, err_text = self.capsys.readouterr()
        return status, out, err_text

    def files(self) -> dict[str, bytes]:
        return {
            str(path.relative_to(self.tree)): path.read_bytes()
            for path in sorted(self.tree.rglob("*"))
            if path.is_file() and ".git" not in path.parts and "__pycache__" not in path.parts
        }

    def refused(self, message: str) -> str:
        before = self.files()
        status, out, err = self.run()
        assert (status, out) == (1, ""), f"not refused: {out}{err}"
        assert err.startswith("error: "), err
        assert message in err, err
        assert self.files() == before
        return err

    def accepted(self, run: int = 10) -> None:
        before = self.files()
        status, out, err = self.run()
        assert (status, err) == (0, ""), err
        assert RUN_URL.format(run) in out
        assert self.files() != before


def ci_run(sha: str, number: int = 10, **changes: Any) -> dict[str, Any]:
    return {
        "id": number,
        "name": "CI",
        "path": CI,
        "event": "push",
        "head_branch": "main",
        "head_sha": sha,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
        "html_url": RUN_URL.format(number),
    } | changes


def job(name: str, conclusion: str | None = "success") -> dict[str, Any]:
    status = "completed" if conclusion else "in_progress"
    return {"name": name, "status": status, "conclusion": conclusion}


def rule(*names: str, app: int | None = ACTIONS) -> dict[str, Any]:
    checks = [{"context": n} | ({} if app is None else {"integration_id": app}) for n in names]
    return {
        "type": "required_status_checks",
        "parameters": {"required_status_checks": checks},
    }


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The files `prepare` writes, in a repository with two commits."""
    tree = tmp_path_factory.mktemp("template")
    source = load(RELEASE)
    paths = [
        *source.PYPROJECTS,
        *source.IMAGE_REFERENCES,
        *source.INSTALL_DOCS,
        source.ADDON_CONFIG,
        source.ADDON_CHANGELOG,
        source.CHANGELOG,
        "scripts/release.py",
    ]
    for path in paths:
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / path, tree / path)
    shutil.copytree(REPO / source.FRAGMENTS, tree / source.FRAGMENTS)
    git(tree, "init", "-q", "-b", "main")
    git(tree, "add", ".")
    git(tree, "commit", "-qm", "one")
    git(tree, "commit", "-qm", "two", "--allow-empty")
    return tree


@pytest.fixture
def world(
    template: Path,
    tmp_path: Path,
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> World:
    tree = tmp_path / "repo"
    shutil.copytree(template, tree)
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GIT_DIR", "GIT_WORK_TREE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("no_proxy", "*")
    head = git(tree, "rev-parse", "HEAD")
    api = Api(
        tip=head,
        runs=[ci_run(head)],
        jobs={10: [job(name) for name in JOBS]},
        rules=[{"type": "deletion"}, rule(*REQUIRED, *PR_ONLY)],
    )
    server.answer = api.answer
    release = load(tree / "scripts" / "release.py")
    monkeypatch.setattr(release, "API_URL", server.url)
    return World(tree, api, release, capsys, head, git(tree, "rev-parse", "HEAD~1"))


# --- what is allowed ------------------------------------------------------------------


def test_a_green_main_is_prepared(world: World) -> None:
    world.accepted()


def test_the_release_branch_and_a_detached_head_at_the_tip_are_allowed(world: World) -> None:
    git(world.tree, "switch", "-q", "-c", "release-9.9.9-rc.1")
    world.accepted()
    git(world.tree, "checkout", "-q", "-f", "--detach", world.head)
    world.accepted()


def test_a_required_check_of_any_app_is_a_green_job(world: World) -> None:
    world.api.rules = [rule(*REQUIRED, app=None)]
    world.accepted()


def test_small_pages_are_read_to_the_end(world: World) -> None:
    world.api.page_size = 1
    world.accepted()


def test_the_api_is_the_one_of_the_product() -> None:
    assert load(RELEASE).API_URL == "https://api.github.com/repos/xomtra/xomtra"


# --- path 1: HEAD is the tip of main ----------------------------------------------------


def test_main_moved_on(world: World) -> None:
    world.api.tip = OTHER
    world.refused(f"the tip of main on GitHub is {OTHER}")


def test_an_older_commit_with_a_green_run(world: World) -> None:
    git(world.tree, "checkout", "-q", "--detach", world.parent)
    world.api.runs.append(ci_run(world.parent, 9))
    world.refused(f"HEAD is {world.parent}")


def test_a_local_commit_on_top(world: World) -> None:
    git(world.tree, "commit", "-qm", "local", "--allow-empty")
    world.refused("the tip of main on GitHub is")


def test_the_repository_of_the_script_counts_not_the_current_folder(
    world: World, template: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(world.tree, "commit", "-qm", "local", "--allow-empty")
    monkeypatch.chdir(template)  # its HEAD is the green tip
    world.refused("the tip of main on GitHub is")


def test_no_repository(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(world.tree.parent))
    shutil.rmtree(world.tree / ".git")
    world.refused("git rev-parse HEAD")


def test_a_repository_without_a_commit(world: World) -> None:
    shutil.rmtree(world.tree / ".git")
    git(world.tree, "init", "-q")
    world.refused("git rev-parse HEAD")


def test_no_git(world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    world.refused("git not found")


# --- path 2: the run of ci.yml ------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"head_sha": OTHER},
        {"head_branch": "claude/topic"},
        {"event": "workflow_dispatch"},
        {"event": "pull_request"},
        {"event": "schedule"},
        {"path": ".github/workflows/validation.yml"},
        {"path": ".github/workflows/release.yml"},
        {"path": ".github/workflows/validation.yml", "name": "CI"},
    ],
    ids=str,
)
def test_only_a_green_run_of_something_else(world: World, changes: dict[str, Any]) -> None:
    world.api.runs = [ci_run(world.head, **changes)]
    world.refused("no CI run of main")


def test_no_run(world: World) -> None:
    world.api.runs = []
    world.refused("no CI run of main")


@pytest.mark.parametrize("status", ["queued", "in_progress", "waiting", "pending", "requested"])
@pytest.mark.parametrize("conclusion", [None, "success"])
def test_an_unfinished_run(world: World, status: str, conclusion: str | None) -> None:
    """With a conclusion: a run that is being repeated."""
    world.api.runs = [ci_run(world.head, status=status, conclusion=conclusion)]
    world.refused("has not finished")


@pytest.mark.parametrize(
    "conclusion",
    [
        "failure",
        "cancelled",
        "skipped",
        "neutral",
        "timed_out",
        "action_required",
        "stale",
        "startup_failure",
        None,
    ],
)
def test_a_finished_run_that_is_not_green(world: World, conclusion: str | None) -> None:
    world.api.runs = [ci_run(world.head, conclusion=conclusion)]
    world.refused("is not green")


@pytest.mark.parametrize("newest_first", [True, False])
@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"conclusion": "failure"}, "is not green"),
        ({"status": "in_progress", "conclusion": None}, "has not finished"),
    ],
)
def test_the_newest_run_decides(
    world: World, changes: dict[str, Any], message: str, newest_first: bool
) -> None:
    """9 and 10: the numbers are compared as numbers, on any page."""
    runs = [ci_run(world.head, 10, **changes), ci_run(world.head, 9)]
    world.api.jobs[9] = world.api.jobs[10]
    world.api.runs = runs if newest_first else runs[::-1]
    world.api.page_size = 1
    world.refused(message)


# --- path 3: every job of the run ----------------------------------------------------------


@pytest.mark.parametrize("name", ["test", "publish (xomtra-ingest)", "addon"])
@pytest.mark.parametrize(
    "conclusion", ["skipped", "failure", "cancelled", "neutral", "timed_out", None]
)
def test_one_job_is_not_green(world: World, name: str, conclusion: str | None) -> None:
    """In a run that calls itself green: required, publish and other jobs alike."""
    jobs = [entry for entry in world.api.jobs[10] if entry["name"] != name]
    world.api.jobs[10] = [*jobs, job(name, conclusion)]
    world.refused(f"are not green: {name} ({conclusion})")


def test_a_red_job_after_a_hundred_green_ones(world: World) -> None:
    more = [job(f"extra {number}") for number in range(100)]
    world.api.jobs[10] += [*more, job("last", "failure")]
    world.refused("last (failure)")


def test_a_red_job_with_the_name_of_a_green_one(world: World) -> None:
    world.api.jobs[10].insert(0, job("test", "failure"))
    world.refused("test (failure)")


def test_the_jobs_of_the_chosen_run_count(world: World) -> None:
    world.api.runs.append(ci_run(world.head, 9))
    world.api.jobs = {9: world.api.jobs[10], 10: [job("test", "skipped")]}
    world.refused("test (skipped)")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N343-1 (low): a list shorter than its total_count is taken as complete",
)
@pytest.mark.parametrize("listed", ["jobs", "runs"])
def test_an_incomplete_list_is_no_proof(world: World, listed: str) -> None:
    """The API names more jobs or runs than it lists: the missing one may be red."""
    world.api.totals[listed] = {"jobs": len(JOBS), "runs": 1}[listed] + 1
    world.refused("not verified")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N343-2 (low): a run without any publish job passes, its images do not exist",
)
def test_a_run_without_publish(world: World) -> None:
    world.api.jobs[10] = [job(name) for name in REQUIRED]
    world.refused("publish")


# --- path 4: every required check -----------------------------------------------------------


@pytest.mark.parametrize("name", REQUIRED)
def test_a_required_check_without_its_job(world: World, name: str) -> None:
    world.api.jobs[10] = [entry for entry in world.api.jobs[10] if entry["name"] != name]
    world.refused(f"without a green job in the CI of main: {name}:")


@pytest.mark.parametrize("name", ["Lint", "contract", "contract (HA next)", "ai-review-2", ""])
def test_a_new_required_check_with_a_similar_name(world: World, name: str) -> None:
    world.api.rules = [rule(*REQUIRED, *PR_ONLY, name)]
    world.refused(f"without a green job in the CI of main: {name}:")


def test_a_second_ruleset_adds_a_check(world: World) -> None:
    world.api.rules.append(rule("sbom"))
    world.api.page_size = 1
    world.refused("without a green job in the CI of main: sbom:")


@pytest.mark.parametrize("name", ["lint", "ai-review"])
def test_a_required_check_of_another_app(world: World, name: str) -> None:
    """A job of GitHub Actions with the same name does not prove it."""
    world.api.rules.append(rule(name, app=ACTIONS + 1))
    world.refused(f"without a green job in the CI of main: {name}:")


@pytest.mark.parametrize("rules", [[], [{"type": "deletion"}], [rule()]], ids=str)
def test_no_required_check_at_all(world: World, rules: list[Any]) -> None:
    world.api.rules = rules
    world.refused("no required checks")


# --- path 5: the API ---------------------------------------------------------------------

FAILURES = {
    **{
        str(code): Reply(code, b'{"message": "no"}')
        for code in (304, 400, 401, 403, 404, 410, 422, 429, 500, 502, 503)
    },
    "empty": Reply(),
    "no content": Reply(204),
    "HTML": Reply(body=b"<html>Unicorn!</html>"),
    "not UTF-8": Reply(body=b'{"\xff": 1}'),
    "broken off": Reply(body=b'{"object": ', length=1000),
    "null": Reply(body=b"null"),
    "text": Reply(body=b'"ok"'),
    "number": Reply(body=b"1"),
    "message": Reply(body=b'{"message": "Not Found"}'),
    "list of null": Reply(body=b"[null]"),
    "wrong types": Reply(body=b'{"object": [], "workflow_runs": {"a": 1}, "jobs": "x"}'),
    "null inside": Reply(body=b'{"object": null, "workflow_runs": null, "jobs": null}'),
    "items without fields": Reply(body=b'{"object": {}, "workflow_runs": [{}], "jobs": [{}]}'),
}


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("failure", FAILURES)
def test_an_answer_that_proves_nothing(world: World, endpoint: str, failure: str) -> None:
    world.api.replies[endpoint] = FAILURES[failure]
    world.refused("the CI of main is not verified")


@pytest.mark.parametrize("endpoint", ["runs", "jobs", "rules"])
@pytest.mark.parametrize("failure", ["502", "message", "empty", "broken off"])
def test_a_later_page_fails(world: World, endpoint: str, failure: str) -> None:
    """The green first page alone is no proof."""
    world.api.replies[endpoint, 2] = FAILURES[failure]
    world.refused("the CI of main is not verified")


def test_a_list_without_an_end(world: World) -> None:
    body = json.dumps({"jobs": world.api.jobs[10]}).encode()
    world.api.replies["jobs"] = Reply(body=body)
    world.refused("too many pages")


def test_no_connection(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    unused = Server(("127.0.0.1", 0), Handler)
    unused.server_close()
    monkeypatch.setattr(world.release, "API_URL", unused.url)
    world.refused("the CI of main is not verified")


def test_an_api_that_does_not_answer(
    world: World, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    release_it = threading.Event()

    def hang(target: str, authorization: str | None) -> Reply:
        release_it.wait(10)
        return world.api.answer(target, authorization)

    real, asked = world.release.urllib.request.urlopen, []

    def impatient(request: Any, timeout: float | None = None) -> Any:
        asked.append(timeout)
        return real(request, timeout=0.2)

    monkeypatch.setattr(world.release.urllib.request, "urlopen", impatient)
    server.answer = hang
    try:
        world.refused("the CI of main is not verified")
    finally:
        release_it.set()
    assert all(timeout is not None and 0 < timeout <= 60 for timeout in asked)


# --- the token ---------------------------------------------------------------------------


@pytest.mark.parametrize("variable", ["GITHUB_TOKEN", "GH_TOKEN"])
@pytest.mark.parametrize("code", [401, 403])
def test_a_refused_token_is_not_printed(
    world: World, monkeypatch: pytest.MonkeyPatch, variable: str, code: int
) -> None:
    monkeypatch.setenv(variable, TOKEN)
    world.api.replies["tip"] = Reply(code, b'{"message": "Bad credentials"}')
    assert TOKEN not in world.refused("the CI of main is not verified")
    assert world.api.seen[0][2] == f"Bearer {TOKEN}"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N343-3 (medium): a token with a line break at its end is printed in the error",
)
@pytest.mark.parametrize("end", ["\n", "\r", "\r\n"], ids=repr)
def test_a_token_with_a_line_break_is_not_printed(
    world: World, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    """From a file with Windows line ends, or read without a strip."""
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN + end)
    _, out, err = world.run()
    assert TOKEN not in out + err


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N343-4 (low): a redirect takes the token to another host",
)
def test_a_redirect_does_not_take_the_token_to_another_host(
    world: World, elsewhere: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The PR: the token is sent only to api.github.com."""
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    received: list[str | None] = []

    def other(target: str, authorization: str | None) -> Reply:
        received.append(authorization)
        return Reply(404, b"{}")

    elsewhere.answer = other
    world.api.replies["tip"] = Reply(302, headers={"Location": f"{elsewhere.url}/x"})
    world.run()
    assert not any(received)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N343-4 (low): the answer of another host is taken as the answer of GitHub",
)
def test_the_answer_of_another_host_is_no_proof(world: World, elsewhere: Server) -> None:
    world.api.tip = OTHER
    lie = Api(tip=world.head)
    elsewhere.answer = lie.answer
    location = f"{elsewhere.url}{ENDPOINTS['tip']}"
    world.api.replies["tip"] = Reply(302, headers={"Location": location})
    world.refused("not verified")


# --- no way around ------------------------------------------------------------------------


@pytest.mark.parametrize("version", ["9.9.9", "9.9.9-alpha.1", "9.9.9-rc.1"])
@pytest.mark.parametrize("lock", [True, False])
def test_every_kind_of_version_is_checked_with_and_without_the_lock(
    world: World, monkeypatch: pytest.MonkeyPatch, version: str, lock: bool
) -> None:
    before = world.files()
    world.api.runs = []
    # A broken check gets as far as `uv lock`, which has no project here.
    monkeypatch.setattr(world.release.shutil, "which", lambda name: name if name == "git" else None)
    status, out, err = world.run(version, lock)
    assert (status, out) == (1, "")
    assert "no CI run of main" in err
    assert world.files() == before


@pytest.mark.parametrize("option", ["--force", "--skip-ci", "--no-ci", "--no-verify"])
def test_there_is_no_switch_to_skip_the_check(world: World, option: str) -> None:
    with pytest.raises(SystemExit) as stopped:
        world.release.main(["prepare", VERSION, option])
    assert stopped.value.code == 2
    assert "unrecognized arguments" in world.capsys.readouterr().err
