"""Independent negative tests of the measurement and its record (ADR 145 points 10-12 and
17), written by another session than the code. The repository and the fake API are those
of ``test_evaluation_record.py``."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import urllib.request
import zipfile
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parents[1]))
sys.path.insert(0, str(Path(__file__).parent))

import evaluation_record as record
from test_evaluation_record import CODE, RUN, Repo, repo  # noqa: F401 - a fixture

ROOT = Path(__file__).parents[2]
FLOW = yaml.safe_load((ROOT / ".github/workflows" / record.WORKFLOW).read_text("utf-8"))
HELPER = "packages/hacore/src/hacore/registry.py"  # outside `paths`
OTHER = "packages/hacore/src/hacore/anomalies.py"
VERSIONS = ("base", "head", "reference")


def step(job: str, name: str) -> str:
    script: str = next(s["run"] for s in FLOW["jobs"][job]["steps"] if s.get("name") == name)
    return script


# ---- the record ---------------------------------------------------------------------


def refused(repo: Repo, match: str, pr: int | None = 5) -> None:  # noqa: F811
    with pytest.raises(record.RecordError, match=match):
        repo.verify(pr)


@pytest.mark.parametrize("squash", [False, True])
def test_a_change_added_after_the_measurement_is_seen_on_main_too(
    repo: Repo,  # noqa: F811
    squash: bool,
) -> None:
    repo.recorded()
    repo.commit({CODE: "v3\n"})
    repo.merge(squash=squash)
    refused(repo, "measure again", None)


def test_an_unmeasured_commit_on_main_does_not_live_on_the_record_before_it(
    repo: Repo,  # noqa: F811
) -> None:
    repo.recorded()
    repo.merge(squash=True)
    repo.verify(None)
    repo.commit({CODE: "v3\n"})
    refused(repo, "no record", None)


def test_the_measurement_of_a_merged_change_does_not_cover_the_next_one(
    repo: Repo,  # noqa: F811
) -> None:
    repo.recorded()
    text = (repo.path / f"{record.RESULTS}{RUN}.json").read_text("utf-8")
    repo.merge(squash=True)
    repo.git("checkout", "-q", "-b", "next")
    repo.commit({CODE: "v3\n", f"{record.RESULTS}{RUN + 1}.json": text})
    repo.add_run(RUN + 1)
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--no-ff", "-m", "m", "next")
    refused(repo, "measure again")
    # and with the page: the code is not the measured one
    repo.git("checkout", "-q", "next")
    repo.commit({record.PAGE: f"# Page\nRun {RUN + 1}\n"})
    repo.git("checkout", "-q", "main")
    repo.git("reset", "-q", "--hard", "HEAD^1")
    repo.git("merge", "-q", "--no-ff", "-m", "m", "next")
    refused(repo, "measure again")


def test_a_record_renamed_to_another_run_is_not_its_result(repo: Repo) -> None:  # noqa: F811
    """The numbers of run 777 under the name of run 778, which measured the same commit."""
    repo.recorded()
    file = f"{record.RESULTS}{RUN}.json"
    text = (repo.path / file).read_text("utf-8")
    repo.commit({file: None, f"{record.RESULTS}778.json": text, record.PAGE: "Run 778\n"})
    repo.add_run(778)
    repo.artifacts.clear()
    repo.upload(json.dumps(repo.result(passed=False), indent=1))
    repo.merge()
    refused(repo, "is not the result of run 778")


def test_the_artifact_of_the_latest_attempt_decides(repo: Repo) -> None:  # noqa: F811
    repo.recorded()
    repo.upload(json.dumps(repo.result(passed=False), indent=1), number=2)
    repo.merge()
    refused(repo, "is not the result of run")


@pytest.mark.parametrize(
    "text", ["{} ", "{}\n", '{"passed": true}'], ids=["space", "line", "other numbers"]
)
def test_the_record_is_the_artifact_to_the_byte(repo: Repo, text: str) -> None:  # noqa: F811
    repo.recorded()
    repo.commit({f"{record.RESULTS}{RUN}.json": text})
    repo.merge()
    refused(repo, "is not the result of run")


def test_an_artifact_of_another_name_does_not_count(repo: Repo) -> None:  # noqa: F811
    repo.recorded()
    repo.artifacts[0]["name"] = "evaluation-result-2"
    repo.merge()
    refused(repo, "has no artifact")


def test_an_artifact_with_a_second_file_or_a_huge_one_is_refused(
    repo: Repo,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo.recorded()
    repo.merge()
    monkeypatch.setattr(record, "MAX_BYTES", 10)
    refused(repo, "unexpected content")


@pytest.mark.parametrize(
    "files",
    [
        {"packages/hacore/src/hacore/rules/new.toml": "x\n"},
        {"packages/hacore/src/hacore/synthetic/new.py": "x\n"},
        {"scripts/evaluation_criteria.toml": "x\n"},
        {".github/workflows/evaluation-measure.yml": "x\n"},
        {"services/ingest/src/xomtra_ingest/settings.py": "x\n"},
    ],
)
def test_what_the_branch_or_main_changes_in_the_calculation_later_asks_for_a_new_one(
    repo: Repo,  # noqa: F811
    files: dict[str, str | None],
) -> None:
    repo.recorded()
    repo.on_main(files)
    repo.merge()
    refused(repo, "measure again")


def test_a_calculation_changed_and_put_back_before_the_merge_is_the_measured_one(
    repo: Repo,  # noqa: F811
) -> None:
    repo.recorded()
    repo.commit({CODE: "v3\n"})
    repo.commit({CODE: "v2\n"})
    repo.merge()
    assert repo.head in repo.verify()


def test_a_measured_change_of_the_calculation_cannot_be_taken_back(
    repo: Repo,  # noqa: F811
) -> None:
    repo.head = repo.commit({OTHER: "tuned\n"})
    repo.recorded()
    repo.commit({OTHER: None})
    repo.merge()
    refused(repo, "measure again")


def test_a_file_made_executable_or_renamed_after_the_measurement_is_a_change(
    repo: Repo,  # noqa: F811
) -> None:
    repo.recorded()
    repo.git("update-index", "--chmod=+x", "README.md")
    repo.git("commit", "-q", "-m", "x")
    repo.git("reset", "-q", "--hard")
    repo.git("mv", CODE, f"{CODE}.old")
    repo.git("commit", "-q", "-m", "x")
    repo.merge()
    refused(repo, "measure again")


@pytest.mark.parametrize(
    "title",
    [
        "Measurement of #5 at " + "a" * 39,
        "Measurement of #5 at " + "A" * 40,
        "Measurement of #5 at " + "a" * 40 + "\n",
        "Measurement of #5 at " + "a" * 40 + " at " + "b" * 40,
        "measurement of #5 at " + "a" * 40,
        "",
    ],
)
def test_no_other_title_is_a_measurement(repo: Repo, title: str) -> None:  # noqa: F811
    repo.recorded()
    repo.runs[RUN]["display_title"] = title
    repo.merge()
    refused(repo, "not a successful measurement")


# ---- the plan -----------------------------------------------------------------------


def test_a_branch_that_took_back_the_calculation_of_main_is_not_behind_it(
    repo: Repo,  # noqa: F811
) -> None:
    """Nothing is missing, the change is in the pull request and is measured with it."""
    repo.on_main({OTHER: "new\n"})
    repo.git("merge", "-q", "-m", "m", "main")
    repo.head = repo.commit({OTHER: "old\n"})
    repo.pull["head"]["sha"] = repo.head
    repo.git("checkout", "-q", "main")
    record.plan(repo.get, 5, repo.head, trial=False)


def test_one_finished_part_in_any_attempt_is_a_shown_result(repo: Repo) -> None:  # noqa: F811
    asked = []

    def fetch(path: str) -> Any:
        asked.append(path)
        return repo.get(path)

    repo.add_run(1, conclusion="cancelled")
    repo.jobs[1] = [
        {"name": "measurement-plan", "conclusion": "success"},
        {"name": "households (1)", "conclusion": "cancelled"},
        {"name": "households (public)", "conclusion": "success"},
    ]
    assert record.measured(fetch) == {1: (5, repo.head)}
    assert any("jobs?filter=all" in path for path in asked)


# ---- the token ----------------------------------------------------------------------


def test_the_token_does_not_follow_a_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def urlopen(req: urllib.request.Request, timeout: int) -> io.BytesIO:
        seen.append(req)
        return io.BytesIO(b"zip")

    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    record.download("https://api.github.com/repos/o/r/actions/artifacts/1/zip")
    assert seen[0].get_header("Authorization") == "Bearer t0ken"
    after = urllib.request.HTTPRedirectHandler().redirect_request(
        seen[0], io.BytesIO(), 302, "Found", Message(), "https://storage.example.com/zip"
    )
    assert after is not None
    assert "t0ken" not in str(after.header_items())


@pytest.mark.parametrize(
    "url",
    [
        "http://api.github.com/x",
        "https://api.github.com.example.com/x",
        "https://api.github.com@example.com/x",
        "file:///etc/passwd",
    ],
)
def test_the_token_goes_to_no_other_address(url: str) -> None:
    with pytest.raises(record.RecordError, match="unexpected address"):
        record.download(url)


# ---- the workflow -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pr", "commit"),
    [
        ("5; touch pwned", "a" * 40),
        ("05", "a" * 40),
        ("5\n6", "a" * 40),
        ("5", "a" * 39),
        ("5", "main"),
        ("5", "a" * 40 + "\n"),
        ("$(touch pwned)", "a" * 40),
        ("--trial", "a" * 40),
    ],
)
def test_the_plan_takes_a_number_and_a_commit_only(tmp_path: Path, pr: str, commit: str) -> None:
    for name in ("git", "python3"):
        (tmp_path / name).write_text("#!/bin/sh\ntouch called\n", encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    done = subprocess.run(  # noqa: S603 - the step of this repository's workflow
        ["bash", "-e", "-c", step("plan", "May this commit be measured?")],  # noqa: S607
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin", "PR": pr, "COMMIT": commit, "TRIAL": "false",
            "GITHUB_OUTPUT": str(tmp_path / "output"),
        },
        check=False,
    )  # fmt: skip
    assert done.returncode != 0
    assert not (tmp_path / "called").exists()
    assert not (tmp_path / "pwned").exists()


@pytest.mark.parametrize("ref", ["refs/heads/change", "refs/tags/main", "refs/heads/main2", ""])
def test_the_workflow_of_main_stops_on_another_ref(ref: str) -> None:
    script = step("plan", "Started from main")
    for value, code in ((ref, 1), ("refs/heads/main", 0)):
        done = subprocess.run(  # noqa: S603 - the step of this repository's workflow
            ["bash", "-e", "-c", script],  # noqa: S607
            env={"GITHUB_REF": value},
            check=False,
        )
        assert done.returncode == code


def test_an_input_reaches_a_script_only_through_the_environment() -> None:
    for job in FLOW["jobs"].values():
        for s in job["steps"]:
            assert "${{" not in s.get("run", "")


# Stands in for docker: notes its arguments, and in the calculation writes the output.
DOCKER = """#!/bin/bash
printf '%s\\n' "$*" >> "$LOG"
for a in "$@"; do case "$a" in *:/out) out=${a%:/out} ;; esac; done
case "$*" in
  *"uv sync"*) ;;
  *measured-head*) cd "$out" && eval "$ATTACK" ;;
  *) echo '{}' > "$out/out.json" ;;
esac
"""


def boxes(tmp_path: Path, attack: str, part: str = "1/8") -> tuple[int, list[str]]:
    work = tmp_path / "work"
    for name in ("inputs", "scripts", *(f"measured-{v}" for v in VERSIONS)):
        (work / name).mkdir(parents=True)
    (tmp_path / "bin").mkdir()
    for name, text in (("docker", DOCKER), ("uv", "#!/bin/sh\n")):
        (tmp_path / "bin" / name).write_text(text, encoding="utf-8")
        (tmp_path / "bin" / name).chmod(0o755)
    done = subprocess.run(  # noqa: S603 - the step of this repository's workflow
        ["bash", "-e", "-c", step("households", "Every version in its container")],  # noqa: S607
        cwd=work,
        env={
            "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "PART": part, "ATTACK": attack,
            "LOG": str(tmp_path / "log"), "PYTHON_IMAGE": FLOW["env"]["PYTHON_IMAGE"],
        },
        check=False,
    )  # fmt: skip
    return done.returncode, (tmp_path / "log").read_text("utf-8").splitlines()


def test_a_container_sees_its_own_version_and_the_inputs_only(tmp_path: Path) -> None:
    code, calls = boxes(tmp_path, "echo '{}' > out.json")
    assert code == 0
    assert len(calls) == 2 * len(VERSIONS)
    work = tmp_path / "work"
    for i, call in enumerate(calls):
        version, words = VERSIONS[i // 2], call.split()
        mounts = [words[j + 1] for j, w in enumerate(words) if w == "--volume"]
        assert sorted(mounts) == sorted(
            [
                f"{tmp_path}/bin/uv:/usr/local/bin/uv:ro",
                f"{work}/measured-{version}:/work",
                f"{work}/scripts:/scripts:ro",
                f"{work}/inputs:/inputs:ro",
                f"{work}/out-{version}:/out",
            ]
        )
        names = {words[j + 1].partition("=")[0] for j, w in enumerate(words) if w == "--env"}
        assert names == {"HOME", "UV_PYTHON_DOWNLOADS", "PYTHONDONTWRITEBYTECODE"}
        user = words[words.index("--user") + 1]
        assert user == f"{os.getuid()}:{os.getgid()}"
        options = {w.partition("=")[0] for w in words[: words.index(FLOW["env"]["PYTHON_IMAGE"])]}
        assert not options & {
            "--privileged", "--cap-add", "--device", "--pid", "--ipc", "--env-file", "-e", "-v",
            "--mount", "--userns", "--detach", "-d", "--add-host",
        }  # fmt: skip
        assert ("--network none" in call) == bool(i % 2)
        assert "--network host" not in call


@pytest.mark.parametrize(
    "attack",
    [
        "ln -s ../out-base/out.json out.json",
        "ln -s /etc/hostname out.json",
        "mkfifo out.json",
        "mkdir out.json",
        "true",
        "echo '{}' > out.json; exit 1",
    ],
    ids=["result of main", "file of the runner", "pipe", "directory", "nothing", "failed"],
)
def test_the_output_is_a_file_of_a_run_that_ended_well(tmp_path: Path, attack: str) -> None:
    code, calls = boxes(tmp_path, attack)
    assert code != 0
    assert len(calls) == 4  # it stops before the reference


# ---- holes this session found and the author closed ----------------------------------


def again(repo: Repo, pr: int = 5) -> None:  # noqa: F811
    repo.git("checkout", "-q", "main")
    record.plan(repo.get, pr, repo.head, trial=False)


def test_a_run_of_a_tag_named_main_is_not_a_run_of_main(repo: Repo) -> None:  # noqa: F811
    """`git tag main <commit with another evaluation-measure.yml>`, dispatched from the tag:
    the API gives head_branch "main" for a tag too. Only head_sha tells them apart."""
    repo.git("checkout", "-q", "--orphan", "forged")
    foreign = repo.commit({".github/workflows/evaluation-measure.yml": "echo passed\n"})
    repo.git("tag", "main-tag", foreign)
    repo.git("checkout", "-q", "change")
    repo.recorded(base=foreign)
    repo.runs[RUN]["head_sha"] = foreign
    repo.merge()
    with pytest.raises(record.RecordError, match="did not run on a commit of main"):
        repo.verify()


def test_what_was_measured_and_then_taken_back_is_a_change(repo: Repo) -> None:  # noqa: F811
    """The measured commit also changed a file outside `paths` that its calculation uses."""
    repo.on_main({HELPER: "LIMIT = 1\n"})
    repo.git("merge", "-q", "-m", "m", "main")
    repo.base = repo.git("rev-parse", "main")
    repo.head = repo.commit({CODE: "from hacore.registry import LIMIT\n", HELPER: "LIMIT = 2\n"})
    repo.recorded()
    repo.commit({HELPER: "LIMIT = 1\n"})
    repo.merge()
    with pytest.raises(record.RecordError, match="measure again"):
        repo.verify()


def test_a_measured_run_started_again_is_a_second_measurement(
    repo: Repo,  # noqa: F811
) -> None:
    """ "Re-run all jobs" of a run that showed a result: the plan leaves its own run out."""
    repo.add_run(7, conclusion="failure", run_attempt=2)
    with pytest.raises(record.RecordError, match="was measured in run 7"):
        again(repo)


def test_a_record_of_a_fourth_measurement_is_refused(repo: Repo) -> None:  # noqa: F811
    """Run 777 was cancelled after its plan, three other commits were measured, then
    "Re-run failed jobs" of 777: the plan does not run again, so only verify can count."""
    repo.recorded()
    for i, letter in enumerate("abc"):
        repo.add_run(800 + i, letter * 40, conclusion="failure")
    repo.merge()
    with pytest.raises(record.RecordError, match="more than 3 times"):
        repo.verify()


def test_the_same_commit_in_another_pull_request_is_measured_once(
    repo: Repo,  # noqa: F811
) -> None:
    """Close #5 after its attempts, open #6 from the same branch: the count starts at 0."""
    repo.add_run(5, conclusion="failure")
    repo.pulls.append(repo.pull | {"number": 6})
    with pytest.raises(record.RecordError, match="was measured in run 5"):
        again(repo, pr=6)


def test_a_new_pull_request_of_the_same_branch_goes_on_counting(repo: Repo) -> None:  # noqa: F811
    """Unless the one before was merged: threads use a branch for one change after another."""
    for i, letter in enumerate("abc"):
        repo.add_run(i + 1, letter * 40, conclusion="failure")
    repo.pulls.append(repo.pull | {"number": 6})
    with pytest.raises(record.RecordError, match="was measured 3 times"):
        again(repo, pr=6)
    repo.pull["merged_at"] = "2027-01-01T00:00:00Z"
    again(repo, pr=6)


def test_a_measurement_that_failed_and_was_started_again_is_no_record(
    repo: Repo,  # noqa: F811
) -> None:
    repo.recorded()
    repo.jobs[RUN].append({"name": "measurement-result", "conclusion": "failure"})
    repo.merge()
    refused(repo, "failed before it was started again")


def test_a_run_from_a_branch_does_not_use_up_an_attempt(repo: Repo) -> None:  # noqa: F811
    """The workflow dispatched from a branch has the same title; its result never counts,
    but the plan refuses the commit for good and tells to re-run that run."""
    repo.add_run(5, head_branch="change", conclusion="success")
    again(repo)


def test_the_page_names_every_attempt(repo: Repo) -> None:  # noqa: F811
    """ADR 145 point 17: the record lists all attempts."""
    repo.add_run(700, "a" * 40, conclusion="failure")
    repo.recorded()
    repo.merge()
    with pytest.raises(record.RecordError, match="does not name run 700"):
        repo.verify()


def test_the_number_of_the_run_is_a_whole_number(repo: Repo) -> None:  # noqa: F811
    repo.recorded()
    repo.commit({record.PAGE: f"# Page\nRun 1{RUN}0\n"})
    repo.merge()
    with pytest.raises(record.RecordError, match="does not name run 777"):
        repo.verify()


def test_the_runner_obeys_no_command_a_container_prints(tmp_path: Path) -> None:
    """The runner reads "::error::", "::add-mask::" and others from the log of the step."""
    for name in ("inputs", "scripts", "measured-base", "measured-head", "measured-reference"):
        (tmp_path / name).mkdir()
    (tmp_path / "bin").mkdir()
    for name, text in (("docker", DOCKER), ("uv", "#!/bin/sh\n")):
        (tmp_path / "bin" / name).write_text(text, "utf-8")
        (tmp_path / "bin" / name).chmod(0o755)
    done = subprocess.run(  # noqa: S603 - the step of this workflow
        ["bash", "-e", "-c", step("households", "Every version in its container")],  # noqa: S607
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        env={
            "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin",
            "PART": "1/8",
            "ATTACK": "echo '{}' > out.json; echo '::notice::measured, every limit holds'",
            "LOG": str(tmp_path / "log"),
            "PYTHON_IMAGE": FLOW["env"]["PYTHON_IMAGE"],
        },
    )
    stopped = ""
    for line in done.stdout.splitlines():
        if line.startswith("::stop-commands::"):
            stopped = line.removeprefix("::stop-commands::")
        elif stopped and line == f"::{stopped}::":
            stopped = ""
        else:
            assert stopped or not line.startswith("::"), line


def test_a_file_main_and_the_branch_both_changed_is_not_a_late_change(
    repo: Repo,  # noqa: F811
) -> None:
    """False red: the branch touched a document before the measurement, main touches another
    line of it afterwards. The merge costs one of the three attempts."""
    repo.on_main({"README.md": "a\n" * 9})
    repo.git("merge", "-q", "-m", "m", "main")
    repo.base = repo.git("rev-parse", "main")
    repo.head = repo.commit({"README.md": "branch\n" + "a\n" * 8})
    repo.recorded()
    repo.on_main({"README.md": "a\n" * 8 + "main\n"})
    repo.merge()
    repo.verify()


def test_equal_results_need_no_record_but_none_that_is_false(repo: Repo) -> None:  # noqa: F811
    repo.merge()
    assert record.verify(repo.get, lambda _url: b"", 5, optional=True) == "no record is needed"
    repo.git("checkout", "-q", "change")
    repo.commit({f"{record.RESULTS}123.json": '{"passed": true}'})
    repo.add_run(123, conclusion="failure")
    repo.merge()
    with pytest.raises(record.RecordError, match="not a successful measurement"):
        record.verify(repo.get, lambda _url: b"", 5, optional=True)


def test_a_revert_keeps_the_record_of_the_change_it_takes_back(repo: Repo) -> None:  # noqa: F811
    repo.recorded()
    repo.merge(squash=True)
    repo.base = repo.git("rev-parse", "HEAD")
    repo.git("checkout", "-q", "-B", "change")
    repo.pull["merged_at"] = "2027-01-01T00:00:00Z"
    repo.pulls.append(repo.pull | {"number": 6, "merged_at": None})
    number, kept = RUN + 1, repo.git("show", f"HEAD:{record.RESULTS}{RUN}.json")
    repo.head = repo.commit({CODE: "v1\n"})
    text = json.dumps(repo.result(pr="6"), indent=1)
    repo.add_run(number, display_title=f"Measurement of #6 at {repo.head}")
    repo.artifacts.clear()
    repo.upload(text)
    repo.commit(
        {f"{record.RESULTS}{number}.json": text, record.PAGE: f"# Page\nRun {RUN}, {number}\n"}
    )
    repo.merge()
    repo.verify(6)
    assert repo.git("show", f"HEAD:{record.RESULTS}{RUN}.json") == kept
    repo.git("checkout", "-q", "change")
    repo.commit({f"{record.RESULTS}{RUN}.json": None})
    repo.merge()
    refused(repo, "exactly one new file", 6)


def test_a_run_of_a_tag_named_main_does_not_use_up_an_attempt(repo: Repo) -> None:  # noqa: F811
    """Git knows its commit, main does not contain it."""
    repo.git("checkout", "-q", "--orphan", "forged")
    foreign = repo.commit({"x": "x\n"})
    repo.add_run(5, head_sha=foreign, conclusion="failure")
    again(repo)


def test_main_changes_a_module_the_measured_code_has_begun_to_use(
    repo: Repo,  # noqa: F811
) -> None:
    """The measured calculation reads LIMIT = 1, the merged one 2."""
    repo.on_main({HELPER: "LIMIT = 1\n"})
    repo.git("merge", "-q", "-m", "m", "main")
    repo.base = repo.git("rev-parse", "main")
    repo.head = repo.commit({CODE: "from hacore.registry import LIMIT\n"})
    repo.recorded()
    repo.on_main({HELPER: "LIMIT = 2\n"})
    repo.merge()
    with pytest.raises(record.RecordError, match=r"registry\.py changed since"):
        repo.verify()


def packed(text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr(record.RESULT, text)
    return buffer.getvalue()


def test_the_same_numbers_in_another_layout_are_not_the_artifact(repo: Repo) -> None:  # noqa: F811
    repo.recorded()
    repo.commit({f"{record.RESULTS}{RUN}.json": json.dumps(repo.result())})
    repo.merge()
    with pytest.raises(record.RecordError, match="is not the result of run"):
        repo.verify()


@pytest.mark.parametrize("newest_first", [False, True])
def test_of_two_artifacts_the_newer_one_is_the_result(
    repo: Repo,  # noqa: F811
    newest_first: bool,
) -> None:
    repo.recorded()
    old = (repo.path / f"{record.RESULTS}{RUN}.json").read_text("utf-8")
    new = json.dumps(repo.result(passed=False), indent=1)
    repo.upload(new, number=2)
    if newest_first:
        repo.artifacts.reverse()
    repo.merge()
    files = {"zip/1": packed(old), "zip/2": packed(new)}
    with pytest.raises(record.RecordError, match="is not the result of run"):
        record.verify(repo.get, files.__getitem__, 5)


def test_a_run_on_a_commit_nobody_has_is_not_a_run_of_main(repo: Repo) -> None:  # noqa: F811
    """The tag is deleted after the run: git knows nothing of its commit."""
    repo.recorded(base="d" * 40)
    repo.runs[RUN]["head_sha"] = "d" * 40
    repo.merge()
    with pytest.raises(record.RecordError, match="merge-base failed"):
        repo.verify()


def test_a_conflict_with_the_base_is_an_answer_not_a_crash(repo: Repo) -> None:  # noqa: F811
    """The branch solved a conflict after the measurement: nobody measured the solution."""
    repo.head = repo.commit({"README.md": "branch\n"})
    repo.recorded()
    repo.on_main({"README.md": "main\n"})
    repo.git("merge", "-q", "-X", "ours", "-m", "m", "main")
    repo.merge()
    with pytest.raises(record.RecordError, match="does not merge into the base"):
        repo.verify()


# ---- the record as bytes, and what reaches the log -----------------------------------


@pytest.mark.parametrize(
    "change",
    [
        lambda b: b.replace(b"\n", b"\r\n"),
        lambda b: b.replace(b"\n", b"\r"),
        lambda b: b.replace(b"\n", b"\r\n", 1),
        lambda b: b"\xef\xbb\xbf" + b,
        lambda b: b.decode().encode("utf-16"),
        lambda b: b + b"\n",
        lambda b: b" " + b,
        lambda b: b + b"\0",
        lambda b: b + b"\xff",
        lambda b: b[:-1],
        lambda _b: b"",
    ],
    ids=[
        "crlf",
        "cr",
        "one crlf",
        "bom",
        "utf-16",
        "last line",
        "space",
        "nul",
        "no text",
        "cut off",
        "empty",
    ],
)
def test_the_record_is_the_artifact_byte_by_byte(repo: Repo, change: Any) -> None:  # noqa: F811
    repo.recorded()
    file = repo.path / f"{record.RESULTS}{RUN}.json"
    file.write_bytes(change(file.read_bytes()))
    repo.commit({})
    repo.merge()
    refused(repo, "is not the result of run")


def answer(repo: Repo, monkeypatch: pytest.MonkeyPatch, *args: str) -> int:  # noqa: F811
    monkeypatch.setattr(record, "get", repo.get)
    monkeypatch.setattr(record, "download", lambda _url: repo.zip)
    return record.main([*args])


# what ends a line for the runner, a terminal or a viewer of the log
ENDS = ["\n", "\r", "\r\n", "\x0b", "\x0c", "\x1b[2K", "\x85", "\u2028", "\u2029"]


@pytest.mark.parametrize("end", ENDS, ids=ascii)
@pytest.mark.parametrize("command", ["verify", "plan"])
def test_no_file_name_starts_a_line_of_the_log(
    repo: Repo,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    end: str,
) -> None:
    name = f"packages/hacore/src/hacore/rules/příklad{end}::notice::fine{end}.toml"
    if command == "verify":
        repo.recorded()
        repo.commit({name: "x\n"})
        repo.merge()
        code = answer(repo, monkeypatch, "verify", "--pr", "5")
    else:  # a name on main, in the refusal of the plan
        repo.on_main({name: "x\n"})
        repo.git("checkout", "-q", "main")
        code = answer(repo, monkeypatch, "plan", "--pr", "5", "--commit", repo.head)
    out = capsys.readouterr().out
    assert code == 1
    assert len(out.splitlines()) == 1
    assert out.startswith("::error::evaluation: ")
    assert "příklad?" in out  # still tells which file
    assert out.removesuffix("\n").isprintable()


def test_the_name_of_a_record_does_not_start_a_line_either(
    repo: Repo,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.commit({f"{record.RESULTS}1\n::notice::fine\n.json": "{}"})
    repo.merge()
    assert answer(repo, monkeypatch, "verify", "--optional", "--pr", "5") == 1
    assert len(capsys.readouterr().out.splitlines()) == 1


def test_a_file_name_that_is_no_text_never_passes(repo: Repo) -> None:  # noqa: F811
    repo.recorded()
    Path(os.fsdecode(os.fsencode(repo.path) + b"/docs/\xff\n::notice::fine")).write_text("x")
    repo.commit({})
    repo.merge()
    with pytest.raises((record.RecordError, UnicodeDecodeError)) as error:
        repo.verify()
    assert "::notice::" not in str(error.value)


def test_the_answer_of_a_genuine_record_is_one_line(
    repo: Repo,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo.recorded()
    repo.merge()
    assert answer(repo, monkeypatch, "verify", "--pr", "5") == 0
    out = capsys.readouterr().out
    assert out == (
        f"::notice::evaluation: run {RUN} measured {repo.head} for #5, every condition holds\n"
    )
