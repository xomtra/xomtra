"""Independent negative tests of the check ``evaluation`` once it accepts a record (ADR 145
points 10 to 13 and 16), written by another session than the code: the deciding step with
the real ``evaluation_record.py``, the token of its job, and what needs public data."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import zipfile
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import duckdb
import pytest
import yaml

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"connected_{name}", HERE / f"{name}.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


negative, covered = _load("test_evaluation_negative"), _load("test_evaluation_cover")
FLOW = yaml.safe_load(negative.WORKFLOW.read_text("utf-8"))
JOB = FLOW["jobs"]["evaluation"]
RUN, RECORD = 777, "docs/evaluation/results/777.json"
PAGE = "docs/analysis-evaluation.md"

# The real script of the base branch, with answers from a file instead of the network.
API = """
def get(path):
    answers = json.loads(Path({file!r}).read_text(encoding="utf-8"))
    return answers[path.partition("?")[0]]


def download(url):
    return Path({zip!r}).read_bytes()


if __name__ =="""


class Connected(negative.Workflow):  # type: ignore[misc, name-defined]
    """A pull request 5 with other results; the cover says ``covers``."""

    def __init__(self, tmp: Path) -> None:
        super().__init__(tmp)
        self.api, self.zip = tmp / "api.json", tmp / "result.zip"
        real = (SCRIPTS / "evaluation_record.py").read_text("utf-8")
        api = API.format(file=str(self.api), zip=str(self.zip))
        self.write("scripts/evaluation_record.py", real.replace("\nif __name__ ==", api))
        self.cover(0)
        for folder in ("docs", "docs/evaluation", "docs/evaluation/results"):
            self.write(f"{folder}/README", "x")
        self.write(PAGE, "# Page\n")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        self.main = self.opened = self.commit("the scripts")
        self.git("checkout", "-q", "-b", "pr")

    def cover(self, code: int) -> None:
        self.write("scripts/evaluation_cover.py", f"print('cover ran')\nraise SystemExit({code})\n")

    def change(self, q: float = 0.002) -> str:
        self.results(negative.result(q=q))
        self.head: str = self.commit("other results")
        return self.head

    def record(self, **more: Any) -> None:
        """A measurement of the current commit and its record in the branch."""
        criteria = (self.origin / "scripts/evaluation_criteria.toml").read_bytes()
        text = json.dumps(
            {
                "pr": "5", "head": self.head, "base": self.main, "first_seed": 1000,
                "criteria": hashlib.sha256(criteria).hexdigest(), "passed": True,
            } | more,
            indent=1,
        )  # fmt: skip
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as z:
            z.writestr("result.json", text)
        self.zip.write_bytes(buffer.getvalue())
        run = {
            "id": RUN, "display_title": f"Measurement of #5 at {self.head}",
            "path": ".github/workflows/evaluation-measure.yml", "event": "workflow_dispatch",
            "head_branch": "main", "head_sha": self.main, "status": "completed",
            "conclusion": "success", "head_repository": {"full_name": "o/r"},
        }  # fmt: skip
        pull = {"number": 5, "merged_at": None, "head": {"label": "o:pr", "sha": self.head}}
        artifact = {
            "id": 1, "name": "evaluation-result", "expired": False, "archive_download_url": "x"
        }  # fmt: skip
        jobs = [{"name": "households (1)", "conclusion": "success"}]
        answers = {
            f"actions/runs/{RUN}": run,
            f"actions/runs/{RUN}/jobs": {"total_count": 1, "jobs": jobs},
            f"actions/runs/{RUN}/artifacts": {"total_count": 1, "artifacts": [artifact]},
            "actions/workflows/evaluation-measure.yml/runs": {
                "total_count": 1,
                "workflow_runs": [run],
            },
            "pulls/5": pull,
            "pulls": [pull],
        }
        self.api.write_text(json.dumps(answers), encoding="utf-8")
        self.write(RECORD, text)
        self.write(PAGE, f"# Page\nRun {RUN}\n")
        self.commit("record")

    def squash(self) -> None:
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--squash", "pr")
        self.commit("change (#5)")


@pytest.fixture
def flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Connected:
    # GitHub sets the name of the repository for every step.
    step = negative.Workflow._step

    def with_repository(self: Any, given: dict[str, Any], *rest: Any) -> bool:
        if "run" in given:
            given = given | {"env": given.get("env", {}) | {"GITHUB_REPOSITORY": "o/r"}}
        done: bool = step(self, given, *rest)
        return done

    monkeypatch.setattr(Connected, "_step", with_repository)
    return Connected(tmp_path)


# ---- the whole way ------------------------------------------------------------------


def test_a_genuine_record_makes_the_check_green_before_and_after_the_merge(
    flow: Connected,
) -> None:
    flow.change()
    flow.record()
    assert flow.check("5") == "success", flow.log
    assert "cover ran" in flow.log
    assert f"run {RUN} measured {flow.head}" in flow.log
    flow.squash()
    assert flow.check_main() == "success", flow.log
    # the next commit of main does not live on it
    flow.results(negative.result(q=0.003))
    flow.commit("another change")
    assert flow.check_main() == "failure"
    assert "no record in" in flow.log


def test_covered_differences_without_a_record_are_red(flow: Connected) -> None:
    flow.change()
    assert flow.check("5") == "failure"
    assert "cover ran" in flow.log
    assert "no record in" in flow.log


@pytest.mark.parametrize("code", [1, 2, 137])
def test_a_genuine_record_does_not_make_up_for_the_cover(flow: Connected, code: int) -> None:
    flow.git("checkout", "-q", "main")
    flow.cover(code)
    flow.main = flow.commit("main")
    flow.git("checkout", "-q", "pr")
    flow.git("merge", "-q", "main")
    flow.change()
    flow.record()
    assert flow.check("5") == "failure"
    assert "cover ran" in flow.log
    assert "every condition holds" not in flow.log


def test_the_cover_and_the_record_check_of_the_pull_request_decide_nothing(
    flow: Connected,
) -> None:
    """The pull request brings scripts that say yes to everything."""
    for name in ("evaluation", "evaluation_cover", "evaluation_record"):
        flow.write(f"scripts/{name}.py", "print('of the pull request')\n")
    flow.change()
    assert flow.check("5") == "failure"
    assert "of the pull request" not in flow.log


def test_the_measurement_of_another_pull_request_is_red(flow: Connected) -> None:
    flow.change()
    flow.record()
    assert flow.check("6") == "failure"
    assert "measured #5" in flow.log


def test_other_results_after_the_measurement_are_red(flow: Connected) -> None:
    flow.change()
    flow.record()
    flow.results(negative.result(q=0.004))
    flow.commit("tuned")
    assert flow.check("5") == "failure"
    assert "results.json changed in the branch after the measurement" in flow.log


def test_a_failed_measurement_is_red(flow: Connected) -> None:
    flow.change()
    flow.record(passed=False)
    assert flow.check("5") == "failure"
    assert "does not hold for this change: passed" in flow.log


@pytest.mark.parametrize("text", [None, '{"passed": true}'], ids=["deleted", "changed"])
def test_equal_results_do_not_open_the_records_of_main(flow: Connected, text: str | None) -> None:
    flow.change()
    flow.record()
    flow.squash()
    flow.git("checkout", "-q", "-B", "pr")
    if text is None:
        (flow.origin / RECORD).unlink()
    else:
        flow.write(RECORD, text)
    flow.commit("history")
    assert flow.check("6") == "failure"
    assert "exactly one new file" in flow.log


def test_an_api_that_answers_nothing_is_red(flow: Connected) -> None:
    flow.change()
    flow.record()
    flow.api.write_text("{}", encoding="utf-8")
    assert flow.check("5") == "failure"


# ---- the code of the job ------------------------------------------------------------


def test_no_file_of_the_pull_request_runs_in_the_deciding_job(flow: Connected) -> None:
    """Modules, settings and hooks at every place Python, uv or git could look for them
    from the checkout of the change, where the last script runs."""
    mark = flow.tmp / "ran"
    evil = f"open({str(mark)!r}, 'a').write(__file__ + '\\n')\n"
    names = ("json", "tomllib", "zipfile", "urllib", "sitecustomize", "usercustomize",
             "evaluation", "evaluation_record", "hashlib", "encodings")  # fmt: skip
    for name in names:
        flow.write(f"{name}.py", evil)
    flow.write("git", f"#!/bin/sh\necho git >> {mark}\n")
    flow.write("python3", f"#!/bin/sh\necho python3 >> {mark}\n")
    for name in ("git", "python3"):
        (flow.origin / name).chmod(0o755)
    flow.write(".gitattributes", "* diff=evil filter=evil merge=evil\n")
    flow.write(".gitconfig", f'[diff "evil"]\n\ttextconv = touch {mark}\n')
    flow.change()
    flow.record()
    assert flow.check("5") == "success", flow.log
    assert not mark.exists(), mark.read_text("utf-8")


def step(tmp_path: Path, codes: dict[str, int], **env: str) -> tuple[int, list[str]]:
    """The last two steps with stand-ins that end as ``codes`` say, and what they called."""
    change = tmp_path / "change"
    change.mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "-q"], *(["commit", "-q", "--allow-empty", "-m", c] for c in "ab")):
        subprocess.run([*git, *args], cwd=change, check=True)  # noqa: S603
    base = subprocess.run(
        ["git", "rev-parse", "HEAD^1"],  # noqa: S607
        cwd=change, check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip
    (tmp_path / "bin").mkdir()
    cases = "\n".join(
        f"  {pattern}) echo {name} >> '{tmp_path}/called'; exit {codes.get(name, 0)} ;;"
        for pattern, name in (
            ("*evaluation.py*", "same"), ("sync*", "sync"),
            ("*evaluation_cover.py*", "cover"), ("*evaluation_record.py*", "verify"),
        )
    )  # fmt: skip
    for name in ("python3", "uv"):
        file = tmp_path / "bin" / name
        file.write_text(f'#!/bin/bash\ncase "$*" in\n{cases}\nesac\nexit 99\n', encoding="utf-8")
        file.chmod(0o755)
    for given in JOB["steps"][-2:]:
        done = subprocess.run(  # noqa: S603 - the steps of this repository's workflow
            ["bash", "-e", "-c", given["run"]],  # noqa: S607
            cwd=tmp_path,
            env={
                "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "PR": "5", "BASE": base,
                "GITHUB_OUTPUT": str(tmp_path / "output"),
            } | env,
            check=False,
            capture_output=True,
        )  # fmt: skip
        if done.returncode:
            break
    return done.returncode, (tmp_path / "called").read_text("utf-8").split()


@pytest.mark.parametrize(
    ("codes", "called"),
    [
        ({"same": 1, "sync": 1}, ["same", "sync"]),
        ({"same": 1, "sync": 2}, ["same", "sync"]),
        ({"same": 1, "cover": 137}, ["same", "sync", "cover"]),
        ({"same": 1, "cover": 139}, ["same", "sync", "cover"]),
        ({"same": 1, "verify": 2}, ["same", "sync", "cover", "verify"]),
        ({"same": 1, "verify": 137}, ["same", "sync", "cover", "verify"]),
        ({"same": 0, "verify": 137}, ["same", "verify"]),
        ({"same": 3}, ["same"]),
        ({"same": 126}, ["same"]),
        ({"same": 127}, ["same"]),
        ({"same": 139}, ["same"]),
    ],
)
def test_a_script_that_breaks_down_is_red(
    tmp_path: Path, codes: dict[str, int], called: list[str]
) -> None:
    code, seen = step(tmp_path, codes)
    assert code != 0
    assert seen == called


@pytest.mark.parametrize("same", [0, 1])
@pytest.mark.parametrize("base", ["", "0" * 40, "HEAD^1"])
def test_a_change_on_another_base_is_red(tmp_path: Path, same: int, base: str) -> None:
    code, seen = step(tmp_path, {"same": same}, BASE=base)
    assert code != 0
    assert "verify" not in seen


# ---- the token ----------------------------------------------------------------------


def test_only_the_last_step_of_the_deciding_job_has_the_token() -> None:
    assert FLOW["permissions"] == {}
    assert JOB["permissions"] == {"contents": "read", "actions": "read"}
    for name in ("base", "head"):
        assert FLOW["jobs"][name]["permissions"] == {"contents": "read"}
        assert "github.token" not in str(FLOW["jobs"][name])
    assert "github.token" not in str([FLOW.get("env"), JOB.get("env"), JOB["steps"][:-1]])
    assert list(JOB["steps"][-1]["env"]) == ["GITHUB_TOKEN", "PR", "BASE", "RECORD"]


def test_the_deciding_job_cannot_pass_over_a_failure() -> None:
    assert JOB["if"] == "always()"
    assert "continue-on-error" not in str(FLOW["jobs"])
    assert not [s for s in JOB["steps"] if "if" in s]
    for s in JOB["steps"]:
        assert "shell" not in s
        assert "set +e" not in s.get("run", "")
    # the inputs of an expression reach the script through the environment only
    assert "${{" not in JOB["steps"][-1]["run"]


# ---- what needs public data ---------------------------------------------------------

cover, inputs, lines = covered.cover, covered.inputs, covered.lines
Lines = Callable[[Callable[[Any], None]], list[str]]


def _drop(h: Any, path: str) -> None:
    h["report"] = [r for r in h["report"] if r["path"] != path]


@pytest.mark.parametrize(
    "change",
    [
        lambda h: covered.report(h, "settings.correlation_method", "v1"),
        lambda h: covered.report(h, "settings.correlation_max_lag_hours", 20),
        lambda h: covered.report(h, "settings.correlation_max_q", 0.05),
        lambda h: covered.report(h, "settings.correlation_min_r", None),
        lambda h: covered.report(h, "settings.correlation_top", "100"),
        lambda h: covered.report(h, "settings.correlation_windows_days.1", 31),
        lambda h: _drop(h, "settings.correlation_top"),
        lambda h: _drop(h, "settings.correlation_windows_days.1"),
        lambda h: h["report"].append({"path": "settings.correlation_new", "value": False}),
        lambda h: h["report"].append({"path": "settings.correlation_new", "value": ""}),
        lambda h: h["report"].append({"path": "settings.correlation_new.0", "value": 0}),
        lambda h: [
            r.update(method=f"{r['method']} and more")
            for r in covered.rows(h)
            if r["window_days"] == 30
        ],
    ],
    ids=[
        "method", "lag", "q", "none", "text", "window", "gone", "one window", "new off",
        "new empty", "new list", "method of one window",
    ],
)  # fmt: skip
def test_another_correlation_needs_public_data(
    lines: Lines,
    change: Callable[[Any], None],
) -> None:
    assert [x for x in lines(change) if "needs public data" in x]


def test_the_check_looks_at_every_household(cover: ModuleType, inputs: Path) -> None:
    base = json.loads((inputs / "base.json").read_text("utf-8"))
    (inputs / "second.duckdb").write_bytes((inputs / "short_history.duckdb").read_bytes())
    base["second"] = copy.deepcopy(base["short_history"])
    head = copy.deepcopy(base)
    covered.report(head["second"], "settings.correlation_min_r", 0.28)
    found = cover.check(base, head, inputs, covered.CRITERIA)
    assert found == ["second: needs public data: settings.correlation_min_r: 0.3 -> 0.28"]


def test_a_changed_setting_of_the_anomalies_needs_none(lines: Lines) -> None:
    assert lines(lambda h: covered.report(h, "settings.anomaly_recent_days", 8)) == []


@pytest.mark.parametrize(
    ("path", "value"),
    [("settings.correlation_new", None), ("settings.correlations_robust", True)],
)
def test_a_new_option_of_the_correlations_needs_public_data(
    lines: Lines, path: str, value: Any
) -> None:
    found = lines(lambda h: h["report"].append({"path": path, "value": value}))
    assert any("needs public data" in x for x in found), found


def test_an_input_file_is_data_only(cover: ModuleType, inputs: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.write_text("t0ken", encoding="utf-8")
    forged = tmp_path / "forged.duckdb"
    forged.write_bytes((inputs / "short_history.duckdb").read_bytes())
    con = duckdb.connect(str(forged))
    con.execute("ALTER TABLE silver.entities RENAME TO real_entities")
    con.execute(
        "CREATE VIEW silver.entities AS SELECT * REPLACE ("
        f"(SELECT content FROM read_text('{other}')) AS name) FROM silver.real_entities"
    )
    con.close()
    with pytest.raises(duckdb.PermissionException):
        cover.facts(forged)
