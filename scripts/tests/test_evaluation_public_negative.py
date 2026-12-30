"""Independent negative tests of the correlations on public data in the measurement (ADR 145
point 16, ADR 157 point 5), written by another session than the code: the download, the
mixed households, the part ``public`` of the workflow, the limits and what they open."""

from __future__ import annotations

import copy
import io
import json
import subprocess
import sys
import tomllib
import zipfile
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import duckdb
import numpy as np
import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parents[1]))
sys.path.insert(0, str(Path(__file__).parent))

import evaluation_measure as measure
import test_evaluation_cover as covering

from hacore.public import fetch, ideal
from hacore.public.houses import House

ev = measure.ev
cover, inputs = covering.cover, covering.inputs  # fixtures
report, rows = covering.report, covering.rows
ROOT = Path(__file__).parents[2]
CRITERIA = tomllib.loads(ev.CRITERIA.read_text(encoding="utf-8"))
MEASURE = CRITERIA["measure"]
WINDOWS = MEASURE["windows"]
FLOW = yaml.safe_load((ROOT / ".github/workflows/evaluation-measure.yml").read_text("utf-8"))
JOB = FLOW["jobs"]["households"]


def step(name: str) -> str:
    script: str = next(s["run"] for s in JOB["steps"] if s.get("name") == name)
    return script


# ---- the decision -------------------------------------------------------------------


def test_the_public_limits_are_those_of_the_decision() -> None:
    """ADR 145 point 16. Only an ADR changes them; ``windows`` opens after a trial."""
    public = dict(MEASURE["public"])
    assert set(public.pop("windows")) <= set(WINDOWS)
    assert public == {
        "households": 20,
        "channels": 3,
        "limits": {"fdr_strict": 0.015, "fdr_gate": 0.015, "cross_context": 0},
    }
    assert measure.DAYS == 90
    assert fetch.datasets()["ideal"]["member_list_sha256"].startswith("b2de5006")
    assert fetch.datasets()["ideal"]["url"].startswith("https://")


# ---- the download -------------------------------------------------------------------

HOME = "auxiliarydata/hourly_readings/home1_hall1_sensor1_room_light.csv.gz"


class Answer(io.BytesIO):
    status = 206

    def __init__(self, body: bytes, size: int) -> None:
        super().__init__(body)
        self.headers = {"Content-Length": str(size)}


def served(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    def answer(_self: Any, headers: dict[str, str], method: str = "GET") -> Answer:
        if method == "HEAD":
            return Answer(b"", len(data))
        low, high = headers["Range"].removeprefix("bytes=").split("-")
        return Answer(data[int(low) : int(high) + 1], len(data))

    monkeypatch.setattr(fetch.RangeFile, "_open", answer)


def archive(*members: tuple[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, body in members:
            z.writestr(name, body)
    return out.getvalue()


def pin(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return fetch.central_directory_sha256(z)


@pytest.mark.parametrize(
    "members",
    [
        [(HOME, b"other")],
        [(HOME, b"value"), (HOME.replace("home1", "home2"), b"more")],
        [(HOME.replace("home1", "home3"), b"value")],
        [("README", b"value")],
    ],
    ids=["content", "one more", "another name", "none"],
)
def test_another_archive_writes_no_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, members: list[tuple[str, bytes]]
) -> None:
    served(monkeypatch, archive(*members))
    data = {"ideal": {"url": "https://x.invalid", "members": ideal.HOURLY}}
    data["ideal"]["member_list_sha256"] = pin(archive((HOME, b"value")))
    monkeypatch.setattr(fetch, "datasets", lambda: data)
    with pytest.raises(ValueError, match="archive changed"):
        fetch.main(["ideal", str(tmp_path / "out")])
    assert not list((tmp_path / "out").iterdir())


def test_content_that_is_not_the_one_of_the_list_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    good = archive((HOME, b"value"))
    served(monkeypatch, good.replace(b"value", b"other"))
    with pytest.raises(zipfile.BadZipFile, match="CRC"):
        fetch.extract("https://x.invalid", ideal.HOURLY, tmp_path, expected_sha256=pin(good))
    assert not list(tmp_path.iterdir())


def test_a_member_does_not_leave_the_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    served(monkeypatch, archive((f"{HOME[:-7]}/../../../../up.csv.gz", b"x")))
    _, written = fetch.extract("https://x.invalid", ideal.HOURLY, tmp_path / "a" / "b")
    assert [p.parent for p in written] == [tmp_path / "a" / "b"]
    assert not (tmp_path / "up.csv.gz").exists()


# ---- the mixed households -----------------------------------------------------------


def homes(count: int) -> list[House]:
    """Homes of other years with rooms of the same names."""
    out = []
    names = ["hall1_light", "kitchen1_humidity", "kitchen1_temperature", "bath1_humidity"]
    for i in range(count):
        values = np.random.default_rng(i).normal(20, 1, (100 * 24, len(names)))
        start = np.datetime64("2010-01-04T00", "h") + np.timedelta64(i * 200 * 24, "h")
        hours = start + np.arange(len(values)).astype("timedelta64[h]")
        out.append(House(f"home{i:03d}", hours, names, values, {n: n[:-6] for n in names}))
    return out


def built(monkeypatch: pytest.MonkeyPatch, out: Path, count: int, *args: str) -> Path:
    monkeypatch.setattr(measure.ideal, "load_dir", lambda _: homes(count))
    assert measure.main(["build", "--public", "x", "--out", str(out), *args]) == 0
    return out


def content(path: Path) -> list[Any]:
    with duckdb.connect(str(path), read_only=True) as con:
        return [
            con.execute(f"SELECT * FROM silver.{t} ORDER BY ALL").fetchall()
            for t in ("entities", "statistics", "registry_current")
        ]


def test_two_homes_share_nothing_the_context_could_explain(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    built(monkeypatch, tmp_path / "in", 5)
    for i in range(MEASURE["public"]["households"]):
        path = tmp_path / "in" / f"public-{i}.duckdb"
        with duckdb.connect(str(path), read_only=True) as con:
            found = con.execute(
                "SELECT entity_id, name, area_id, label_ids FROM silver.entities"
            ).fetchall()
            areas = {
                a for (a,) in con.execute("SELECT item_id FROM silver.registry_current").fetchall()
            }
        per_home: dict[str, set[str]] = {}
        for entity, name, area, labels in found:
            home = entity.removeprefix("sensor.").split("_")[0]
            per_home.setdefault(home, set()).add(area)
            assert not labels  # none is left out of the analysis
            assert not any(word in f"{entity} {name}" for word in ("hall", "kitchen", "bath"))
        assert len(per_home) == 5
        assert len(found) == 5 * MEASURE["public"]["channels"]
        assert sum(len(a) for a in per_home.values()) == len(set().union(*per_home.values()))
        assert set().union(*per_home.values()) <= areas
    index = json.loads((tmp_path / "in" / "index.json").read_text("utf-8"))
    assert {v["outside_temp"] for v in index.values()} == {""}


def test_every_build_gives_the_same_households(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Base and head get one build, but a measurement has to be one that can be repeated."""
    a, b = built(monkeypatch, tmp_path / "a", 3), built(monkeypatch, tmp_path / "b", 3)
    assert content(a / "public-0.duckdb") == content(b / "public-0.duckdb")
    assert content(a / "public-0.duckdb") != content(a / "public-1.duckdb")


@pytest.mark.parametrize("count", [0, 1])
def test_too_few_homes_are_no_household(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, count: int
) -> None:
    with pytest.raises(ValueError, match="fewer than two homes"):
        built(monkeypatch, tmp_path / "in", count)
    assert not (tmp_path / "in" / "index.json").exists()


# ---- the workflow -------------------------------------------------------------------

TOOL = """#!/bin/bash
printf '%s\\n' "$(basename "$0") $*" >> "$LOG"
case "$*" in *"$BREAKS"*) [ -z "$BREAKS" ] || exit 1 ;; esac
for a in "$@"; do case "$a" in *:/out) out=${a%:/out} ;; esac; done
case "$*" in *evaluation_run.py*) echo '{}' > "$out/out.json" ;; esac
"""


def ran(tmp_path: Path, name: str, part: str, breaks: str = "") -> tuple[int, list[str]]:
    """A step of the job ``households`` with stand-ins for uv and docker."""
    work = tmp_path / "work"
    for d in ("base/scripts", "head", "reference", "inputs"):
        (work / d).mkdir(parents=True, exist_ok=True)
    if name != "Households of this part":
        for d in ("scripts", "measured-base", "measured-head", "measured-reference"):
            (work / d).mkdir()
    (tmp_path / "bin").mkdir()
    for tool in ("uv", "docker"):
        (tmp_path / "bin" / tool).write_text(TOOL, encoding="utf-8")
        (tmp_path / "bin" / tool).chmod(0o755)
    env = {k: v.replace("${{ matrix.part }}", part) for k, v in JOB["env"].items()}
    done = subprocess.run(  # noqa: S603 - the step of this repository's workflow
        ["bash", "-e", "-c", step(name)],  # noqa: S607
        cwd=work,
        env={
            "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "PART": env["PART"], "SEED": "1000",
            "LOG": str(tmp_path / "log"), "RUNNER_TEMP": str(tmp_path / "temp"),
            "PYTHON_IMAGE": FLOW["env"]["PYTHON_IMAGE"], "BREAKS": breaks,
        },
        check=False,
    )  # fmt: skip
    return done.returncode, (tmp_path / "log").read_text("utf-8").splitlines()


def test_the_parts_are_all_shards_and_the_public_data() -> None:
    parts = JOB["strategy"]["matrix"]["part"]
    count = int(JOB["env"]["PART"].partition("/")[2])
    assert parts == [*range(1, count + 1), "public"]
    assert "continue-on-error" not in str(FLOW["jobs"])
    assert "if" not in JOB
    # its job counts as one that shows a result, like the others
    assert JOB["name"].replace("${{ matrix.part }}", "public") == "households (public)"


def test_only_the_public_part_downloads_and_with_the_code_of_main(tmp_path: Path) -> None:
    for part in ("public", "8"):
        code, calls = ran(tmp_path / part, "Households of this part", part)
        assert code == 0
        assert all("--project base" in c for c in calls)
        assert [c for c in calls if "public.fetch" in c or "--public" in c] == (
            calls[1:] if part == "public" else []
        )
        assert ("--shard 8/8 --first-seed 1000" in calls[-1]) == (part == "8")
    assert len(ran(tmp_path / "again", "Households of this part", "public")[1]) == 3


def test_without_the_download_nothing_is_built(tmp_path: Path) -> None:
    code, calls = ran(tmp_path, "Households of this part", "public", breaks="public.fetch")
    assert code != 0
    assert not [c for c in calls if " build " in c]
    assert (tmp_path / "work" / "head").exists()  # the step ended there


def test_the_public_part_shows_the_code_of_the_pull_request_its_inputs_only(
    tmp_path: Path,
) -> None:
    code, calls = ran(tmp_path, "Every version in its container", "public")
    assert code == 0
    assert len(calls) == 4
    for i, call in enumerate(calls):
        words, version = call.split(), ("base", "head")[i // 2]
        mounts = {
            words[j + 1].rpartition("/work/")[2] for j, w in enumerate(words) if w == "--volume"
        }
        assert mounts == {
            f"{tmp_path}/bin/uv:/usr/local/bin/uv:ro", f"measured-{version}:/work",
            "scripts:/scripts:ro", "inputs:/inputs:ro", f"out-{version}:/out",
        }  # fmt: skip
        assert str(tmp_path / "temp") not in call
        assert ("--network none" in call) == bool(i % 2)
        assert "--cap-drop ALL --security-opt no-new-privileges" in call
        assert "--only" not in call


@pytest.mark.parametrize(
    ("part", "versions"), [("public", ["base", "head"]), ("3", ["base", "head", "reference"])]
)
def test_the_score_gets_every_version_of_its_part(
    tmp_path: Path, part: str, versions: list[str]
) -> None:
    code, calls = ran(tmp_path, "Score", part)
    assert code == 0
    assert f"--out scores-{part}.json" in calls[0]
    assert calls[0].split()[-len(versions) - 1 :] == [
        f"scores-{part}.json", *(f"out-{v}/out.json" for v in versions)
    ]  # fmt: skip


# ---- the score ----------------------------------------------------------------------


def finding(a: str, b: str, *flags: str, **more: Any) -> dict[str, Any]:
    return {
        "finding_type": "correlation", "window_days": 365, "entity_id": f"sensor.{a}_channel_0",
        "related_entity_id": f"sensor.{b}_channel_1", "flags": list(flags),
    } | more  # fmt: skip


def test_a_false_finding_is_counted_whatever_its_flags_say() -> None:
    a, b = "home001", "home010"
    assert measure.public(
        [
            finding(a, a, "same_area"),
            finding(a, a),
            finding(a, b),
            finding(a, b, "trivial"),
            finding(a, b, "indirect", "house_context"),
            finding(b, a, "same_area"),
            finding("home01", "home010"),
        ]
    ) == {"fdr_strict": [5, 7], "fdr_gate": [3, 4], "cross_context": [2, 1]}


def test_each_window_counts_its_own_correlations() -> None:
    found = [
        finding("home001", "home002"),
        finding("home001", "home002", window_days=30, flags=["same_area"]),
        finding("home001", "home002", window_days=30, finding_type="anomaly"),
    ]
    one: dict[str, Any] = {"public-0": {"finding": found}}
    result = measure.score({}, {"base": one, "head": one, "reference": {}}, WINDOWS)
    assert result["public-0"]["head"] == {
        "365": {"fdr_strict": [1, 1], "fdr_gate": [1, 1], "cross_context": [0, 1]},
        "30": {"fdr_strict": [1, 1], "fdr_gate": [0, 0], "cross_context": [1, 1]},
    }


@pytest.mark.parametrize(
    ("base", "head", "reference"),
    [("01", "0", ""), ("0", "01", ""), ("0", "0", "0"), ("0", "", "")],
)
def test_the_versions_hold_the_same_public_households(base: str, head: str, reference: str) -> None:
    outputs = {
        v: {f"public-{i}": {"finding": []} for i in names}
        for v, names in (("base", base), ("head", head), ("reference", reference))
    }
    with pytest.raises(ev.OutputError, match="other households"):
        measure.score({}, outputs, WINDOWS)


def test_a_shard_does_not_pass_without_the_reference() -> None:
    name = "correlations-apartment-20"
    specs = dict(measure.plan(20, 1, 1))
    one: dict[str, Any] = {name: {"finding": []}}
    with pytest.raises(ev.OutputError, match="other households"):
        measure.score(specs, {"base": one, "head": one, "reference": {}}, WINDOWS)


# ---- the limits ---------------------------------------------------------------------

GOOD = {"fdr_strict": [0, 50], "fdr_gate": [0, 40], "cross_context": [0, 1]}


def scores() -> dict[str, Any]:
    correlation = {k: [0, 50] for k in ("fdr_strict", *MEASURE["correlations"]["base"])}
    out: dict[str, Any] = {}
    for name, _ in measure.plan(1000, 1, 1):
        kind = name.split("-")[0]
        one: Any = {"false": [0, 100.0]} if kind == "null" else {"spike >=6": [9, 10]}
        if kind == "correlations":
            one = {str(w): dict(correlation) for w in WINDOWS}
        out[name] = {v: copy.deepcopy(one) for v in ("base", "head", "reference")}
    for i in range(20):
        out[f"public-{i}"] = {
            v: {str(w): copy.deepcopy(GOOD) for w in WINDOWS} for v in ("base", "head")
        }
    return out


def failed(result: dict[str, Any], windows: list[Any]) -> list[tuple[str, str]]:
    limits = copy.deepcopy(MEASURE)
    limits["public"]["windows"] = windows
    lines = measure.judge(result, limits, WINDOWS, 20)
    assert len([x for x in lines if x["where"].startswith("public data")]) == 3 * len(WINDOWS)
    return [(x["where"], x["metric"]) for x in lines if not x["ok"]]


@pytest.mark.parametrize("window", WINDOWS)
@pytest.mark.parametrize(
    ("metric", "at", "over"),
    [("fdr_strict", 15, 16), ("fdr_gate", 12, 13), ("cross_context", 0, 1)],
)
def test_the_limit_itself_holds_and_one_more_does_not(
    window: int, metric: str, at: int, over: int
) -> None:
    for count, expected in ((at, []), (over, [(f"public data, {window} days", metric)])):
        result = scores()
        result["public-19"]["head"][str(window)][metric][0] = count  # of 1000, 800, 20
        assert failed(result, WINDOWS) == expected


def test_a_household_with_many_findings_weighs_more() -> None:
    """The share of all findings, not the mean of the shares."""
    result = scores()
    result["public-0"]["head"]["365"]["fdr_strict"] = [100, 4000]  # 2 %; mean of shares 0.1 %
    assert failed(result, [365]) == [("public data, 365 days", "fdr_strict")]


@pytest.mark.parametrize(
    "value", [[0, 0], [float("nan"), 50], [0, float("nan")], [float("inf"), 50]]
)
def test_no_finding_and_no_number_are_no_good_result(value: list[float]) -> None:
    result = scores()
    for i in range(20):
        result[f"public-{i}"]["head"]["30"]["fdr_gate"] = value
    assert failed(result, WINDOWS) == [("public data, 30 days", "fdr_gate")]


def test_a_bad_base_does_not_excuse_or_fail_the_head() -> None:
    result = scores()
    result["public-0"]["base"]["365"]["cross_context"] = [1, 1]
    assert failed(result, WINDOWS) == []
    result["public-0"]["head"]["365"]["cross_context"] = [1, 1]
    assert failed(result, WINDOWS) == [("public data, 365 days", "cross_context")]


def test_the_result_says_which_limits_did_not_count() -> None:
    result = scores()
    for w in WINDOWS:
        result["public-0"]["head"][str(w)]["fdr_strict"] = [50, 50]
    limits = copy.deepcopy(MEASURE)
    limits["public"]["windows"] = [365]
    lines = [x for x in measure.judge(result, limits, WINDOWS, 20) if "decides" in x]
    assert {(x["where"], x["decides"]) for x in lines} == {
        ("public data, 365 days", True),
        ("public data, 30 days", False),
    }
    assert [x["value"] for x in lines if x["metric"] == "fdr_strict"] == [0.05, 0.05]
    assert [x["ok"] for x in lines if x["metric"] == "fdr_strict"] == [False, True]


# ---- all parts ----------------------------------------------------------------------


@pytest.mark.parametrize("first", ["1000", "20"])
@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda s: s.pop("public-7"), "1 households were not measured"),
        (lambda s: [s.pop(f"public-{i}") for i in range(20)], "20 households were not measured"),
        (lambda s: s.update({"public-20": s["public-0"]}), "1 households are not in the plan"),
        (lambda s: s.update({"public-01": s.pop("public-1")}), "1 households are not in the plan"),
    ],
    ids=["one missing", "no part public", "one more", "another name"],
)
def test_the_judge_needs_the_public_households_of_the_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], first: str,
    change: Callable[[dict[str, Any]], Any], message: str,
) -> None:  # fmt: skip
    small = scores()
    all_ = {n: small[next(k for k in small if k.split("-")[0] == n.split("-")[0])]
            for n, _ in measure.plan(int(first), 40, 20)}  # fmt: skip
    all_ |= {n: v for n, v in small.items() if n.startswith("public-")}
    change(all_)
    (tmp_path / "s.json").write_text(json.dumps(all_), encoding="utf-8")
    out = tmp_path / "r.json"
    args = ["judge", str(tmp_path / "s.json"), "--out", str(out), "--first-seed", first]
    assert measure.main(args) == 2
    assert message in capsys.readouterr().out
    assert not out.exists()


def test_a_public_household_of_two_parts_is_refused(tmp_path: Path) -> None:
    for name in ("a", "b"):
        (tmp_path / name).write_text('{"public-0": {}}', encoding="utf-8")
    with pytest.raises(ev.OutputError, match="in two parts"):
        measure._merged([tmp_path / "a", tmp_path / "b"], {"public-0"})


# ---- what the limits open -----------------------------------------------------------

Q = "settings.correlation_max_q"


def covered(
    cover: ModuleType,
    inputs: Path,
    windows: list[Any],
    change: Callable[[Any], Any],
) -> list[str]:
    criteria = copy.deepcopy(CRITERIA)
    criteria["measure"]["public"]["windows"] = windows
    base = json.loads((inputs / "base.json").read_text(encoding="utf-8"))
    head = copy.deepcopy(base)
    change(head["short_history"])
    found: list[str] = cover.check(base, head, inputs, criteria)
    return found


@pytest.mark.parametrize(
    "windows",
    [[], [365], [30], [30, 30], [365, 60], [60, 90], ["365", "30"], [True, 365]],
    ids=str,
)
def test_public_data_open_nothing_until_every_window_counts(
    cover: ModuleType,
    inputs: Path,
    windows: list[Any],
) -> None:
    found = covered(cover, inputs, windows, lambda h: report(h, Q, 0.05))
    assert found == [f"short_history: needs public data: {Q}: 0.01 -> 0.05"]


def test_with_every_window_the_measurement_decides_on_another_default(
    cover: ModuleType,
    inputs: Path,
) -> None:
    for windows in (WINDOWS, WINDOWS[::-1]):
        assert covered(cover, inputs, windows, lambda h: report(h, Q, 0.05)) == []


@pytest.mark.parametrize(
    "change",
    [
        lambda h: report(h, "settings.correlation_windows_days.1", 31),
        lambda h: [r.update(rank=r["rank"] + 1) for r in rows(h)],
        lambda h: h["finding"].pop(),
        lambda h: [r["flags"].append("unheard_of") for r in rows(h)],
    ],
    ids=["another window", "rank", "one less without its counts", "flag"],
)
def test_public_data_open_nothing_else(
    cover: ModuleType,
    inputs: Path,
    change: Callable[[Any], Any],
) -> None:
    assert covered(cover, inputs, WINDOWS, change)
