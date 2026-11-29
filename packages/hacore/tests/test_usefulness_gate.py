import csv
import json
from pathlib import Path

import numpy as np
import pytest

from hacore.public import rating_kit as rk
from hacore.public import usefulness_gate as ug

RATERS = ("r1", "r2", "r3")
ROLES = ("ai:technician", "ai:owner", "ai:adviser")
CZ = {
    "fault": "porucha",
    "savings": "úspora",
    "automation": "automatizace",
    "behaviour": "chování",
    "none": "žádný",
}


def panel_files(noise_ai: float, *, seed: int = 0, houses: int = 20, per_house: int = 10):
    """A human sample with a latent usefulness, three humans (the first in Czech) and
    three AI roles with independent noise."""
    rng = np.random.default_rng(seed)
    sample, forms, ai = [], {r: [] for r in RATERS}, []
    for h in range(houses):
        effect = rng.normal(0, 0.3)
        for k in range(per_house):
            sid = f"h{h:02d}f{k:02d}"
            latent = rng.normal(2.5, 1.0) + effect
            cat = rk.CATEGORIES[int(rng.integers(0, 5))]
            sample.append(
                {
                    "sample_id": sid,
                    "dataset": "ideal",
                    "house": f"home{h}",
                    "split": "validation" if h % 2 else "test",
                    "human": "True",
                }
            )

            def cut(x: float) -> int:
                return int(np.clip(np.round(x), 1, 4))

            for i, r in enumerate(RATERS):
                u = cut(latent + rng.normal(0, 0.35))
                yes, cats = ("ano", CZ) if i == 0 else ("yes", {c: c for c in CZ})
                forms[r].append(
                    {
                        "sample_id": sid,
                        "usefulness": str(u),
                        "trivial": yes if latent < 1.8 else ("ne" if i == 0 else "no"),
                        "category": cats[cat],
                        "note": "",
                    }
                )
            for role in ROLES:
                ai.append(
                    {
                        "sample_id": sid,
                        "rater": role,
                        "usefulness": cut(latent + rng.normal(0, noise_ai)),
                        "trivial": str(latent < 1.8),
                        "category": cat,
                    }
                )
    # A calibration finding outside the human sample is ignored.
    sample.append(
        {
            "sample_id": "calib",
            "dataset": "ideal",
            "house": "home99",
            "split": "calibration",
            "human": "False",
        }
    )
    return sample, forms, ai


def revotes(sample, forms) -> list[dict[str, str]]:
    """The panel's revote: everyone moves to the median of their first ratings."""
    by = {r: {x["sample_id"]: int(x["usefulness"]) for x in forms[r]} for r in RATERS}
    out = []
    for s in sample:
        sid = s["sample_id"]
        if sid not in by["r1"]:
            continue
        first = [by[r][sid] for r in RATERS]
        if max(first) - min(first) >= 2:
            m = sorted(first)[1]
            out.append({"sample_id": sid, "revote": f"{m} {m} {first[0]}", "reason": "discussed"})
    return out


def test_good_ai_passes_the_gate() -> None:
    sample, forms, ai = panel_files(0.35)
    panel = ug.load(sample, forms, revotes(sample, forms), ai)
    report = ug.evaluate(panel, n_boot=300)
    assert report["counts"]["findings"] == 200
    assert report["counts"]["households"] == 20
    assert report["counts"]["errors"] == []
    assert report["decision"] == "pass", report["conditions"]
    lower = report["conditions"][1]["lower"]
    assert lower is not None
    assert lower >= ug.AI_ALPHA_LOWER
    assert report["secondary"]["trivial"]["alpha_humans"] == pytest.approx(1.0)
    assert set(report["secondary"]["alpha_ai_vs_humans_by_split"]) == {"test", "validation"}


def test_noisy_ai_fails_the_gate() -> None:
    sample, forms, ai = panel_files(2.0)
    report = ug.evaluate(ug.load(sample, forms, revotes(sample, forms), ai), n_boot=300)
    assert report["decision"] == "fail"
    assert report["conditions"][0]["pass"] is True
    assert report["conditions"][1]["pass"] is False


def test_missing_pieces_make_it_incomplete() -> None:
    sample, forms, ai = panel_files(0.35)
    forms["r2"][5]["usefulness"] = ""
    forms["r2"][5]["trivial"] = ""
    forms["r2"][5]["category"] = ""
    forms["r3"][7]["category"] = "maybe"
    report = ug.evaluate(ug.load(sample, forms, [], ai[:-1]), n_boot=50)
    counts = report["counts"]
    assert report["decision"] == "incomplete"
    assert counts["rated"]["r2"] == 199
    assert counts["ai_missing"] == 1
    assert counts["pending_discussion"]  # spreads >= 2 without a revote
    assert any("maybe" in e for e in counts["errors"])


def test_revote_parsing() -> None:
    assert ug.parse_revote("3 3 2") == [3, 3, 2]
    assert ug.parse_revote("3;2;2") == [3, 2, 2]
    assert ug.parse_revote("") is None
    with pytest.raises(ValueError, match="revote"):
        ug.parse_revote("3 3")
    with pytest.raises(ValueError, match="revote"):
        ug.parse_revote("3 5 2")


def test_answers_in_any_language() -> None:
    assert ug.normalise_any("3", "ja", "Einsparung") == rk.load_rubric("de").normalise(
        "3", "ja", "Einsparung"
    )
    assert ug.normalise_any("2", "ne", "porucha") == (2, False, "fault")
    assert ug.normalise_any("4", "yes", "none") == (4, True, "none")


def _write(path: Path, rows: list[dict], columns: list[str], sep: str = ",") -> None:
    with path.open("w", newline="", encoding="utf-8-sig" if sep == ";" else "utf-8") as f:
        w = csv.DictWriter(f, fieldnames=columns, delimiter=sep, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def test_cli_reads_spreadsheet_csv(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sample, forms, ai = panel_files(0.35)
    _write(tmp_path / "sample.csv", sample, ["sample_id", "dataset", "house", "split", "human"])
    d = tmp_path / "forms"
    d.mkdir()
    for r in RATERS:
        # r1 saved back from a spreadsheet in a Czech locale: BOM and semicolons.
        _write(d / f"form-{r}.csv", forms[r], list(rk.FORM_COLUMNS), ";" if r == "r1" else ",")
    _write(tmp_path / "adj.csv", revotes(sample, forms), ["sample_id", "revote", "reason"])
    _write(tmp_path / "ai.csv", ai, ["sample_id", "rater", "usefulness", "trivial", "category"])
    code = ug.main(
        [
            "--sample",
            str(tmp_path / "sample.csv"),
            "--forms",
            str(d),
            "--adjudication",
            str(tmp_path / "adj.csv"),
            "--ai",
            str(tmp_path / "ai.csv"),
            "--out",
            str(tmp_path / "gate.json"),
            "--resamples",
            "100",
        ]
    )
    report = json.loads((tmp_path / "gate.json").read_text("utf-8"))
    assert code == 0
    assert report["decision"] == "pass"
    assert report["counts"]["rated"] == {"r1": 200, "r2": 200, "r3": 200}
    assert json.loads(capsys.readouterr().out)["decision"] == "pass"
