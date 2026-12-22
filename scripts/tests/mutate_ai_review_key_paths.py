"""Seeded faults for the key of a kept verdict (MOST 2.2.1, 14.1 "Relaxing, removing and
automating" point 3, and 17.11): the evidence for ``test_ai_review_key_paths_negative.py``.

Written by a session other than the author of PR #344. Each fault breaks one path of the
manual step of ADR 134 point 2E, or a path that step does not name, in a temporary copy of
``scripts/ai_review.py``; the tests must catch every one. Not required to be unique to one
path, but every path has at least one.

    uv run python scripts/tests/mutate_ai_review_key_paths.py

Exit status 0 when the unchanged code passes, every fault is caught by a failed assertion
and every path of the manual step has a fault.
"""

import importlib.util
import shutil
import sys
import tempfile
from pathlib import Path

TESTS = Path(__file__).resolve().parent
TEST = "test_ai_review_key_paths_negative.py"
MAIN, TEXT = "a merge into main", "the text of the PR"
MODEL, PARTIAL, OTHER = "the model or effort", "an incomplete run", "not in the manual step"
MANUAL_STEP = (MAIN, TEXT, MODEL, PARTIAL)

# (path, name, original text, faulty text); the original must occur exactly once.
FAULTS = [
    (
        MAIN,
        "the commit of the pull request's base, not the tip",
        'return str(github("GET", f"/repos/{repo}/git/ref/heads/{ref}")["object"]["sha"])',
        'return str(pr["base"]["sha"])',
    ),
    (
        MAIN,
        "always the tip of main, whatever the base",
        'ref = urllib.parse.quote(pr["base"]["ref"], safe="/")',
        'ref = "main"',
    ),
    (MAIN, "a constant instead of the tip", '"base": tip,', '"base": "0" * 40,'),
    (
        MAIN,
        "a new tip is only reported",
        "for part, text in KEY_PARTS.items() if was[part] != now[part]]",
        'for part, text in KEY_PARTS.items() if part != "base" and was[part] != now[part]]',
    ),
    (TEXT, "without the title", 'digest([pr.get("title") or "", ', "digest(["),
    (TEXT, "without the description", 'pr.get("body") or "", labels]', "labels]"),
    (TEXT, "without the labels", 'pr.get("body") or "", labels]', 'pr.get("body") or ""]'),
    (
        TEXT,
        "spaces around the description ignored",
        'pr.get("body") or "", labels]',
        '(pr.get("body") or "").strip(), labels]',
    ),
    (
        TEXT,
        "only the start of the description",
        'pr.get("body") or "", labels]',
        '(pr.get("body") or "")[:50000], labels]',
    ),
    (
        TEXT,
        "the case of the title ignored",
        'digest([pr.get("title") or "", ',
        'digest([(pr.get("title") or "").lower(), ',
    ),
    (
        TEXT,
        "the case of the labels ignored",
        'labels = sorted(label["name"] for label',
        'labels = sorted(label["name"].lower() for label',
    ),
    (
        TEXT,
        "labels joined into one text",
        'pr.get("body") or "", labels]',
        'pr.get("body") or "", ", ".join(labels)]',
    ),
    (
        TEXT,
        "title and description in any order",
        'digest([pr.get("title") or "", pr.get("body") or "", labels])',
        'digest([sorted([pr.get("title") or "", pr.get("body") or ""]), labels])',
    ),
    (MODEL, "without the model", "digest(settings())", "digest(settings()[1])"),
    (MODEL, "without the effort", "digest(settings())", "digest(settings()[0])"),
    (
        MODEL,
        "the family of the model only",
        "digest(settings())",
        'digest([settings()[0].split("-")[:3], settings()[1]])',
    ),
    (
        MODEL,
        "the version of the model without its date",
        "digest(settings())",
        "digest([settings()[0][:16], settings()[1]])",
    ),
    (
        MODEL,
        "a run by a model that is not allowed counts",
        "    if not ALLOWED_MODEL.fullmatch(message.model):\n",
        "    if False:\n",
    ),
    (
        PARTIAL,
        "an unfinished run counts",
        'if not done or last.get("conclusion") not in ("success", "failure"):',
        'if last.get("conclusion") not in ("success", "failure", None):',
    ),
    (
        PARTIAL,
        "a queued run is not the newest",
        'key=lambda r: r.get("started_at") or "~"',
        'key=lambda r: r.get("started_at") or ""',
    ),
    (
        PARTIAL,
        "the newest full run instead of the newest run",
        '        and own not in (r.get("details_url") or "")\n',
        '        and own not in (r.get("details_url") or "")\n'
        '        and r.get("conclusion") in ("success", "failure")\n'
        "        and model_verdict(repo, r)\n",
    ),
    (
        PARTIAL,
        "a run without the model's answer counts",
        "        if found is None or (",
        "        found = found or (0, key)\n        if (",
    ),
    (
        PARTIAL,
        "a red run without a high finding counts",
        'if found is None or (last["conclusion"] == "success") != (found[0] == 0):',
        'if found is None or (last["conclusion"] == "success" and found[0]):',
    ),
    (
        PARTIAL,
        "an outage leaves counts and a key",
        "        return failed(repo, number, pr, err)\n",
        '        print(f"::notice title={STATE_TITLE}::{counts([])} {key}")\n'
        "        return failed(repo, number, pr, err)\n",
    ),
    (OTHER, "the key is not compared", "        if changed:\n", "        if False:\n"),
    (
        OTHER,
        "a missing key matches",
        '        return ["what it was given for is not known"]',
        "        return []",
    ),
    (OTHER, "without the script", '"script": digest(files),', '"script": digest(""),'),
    (
        OTHER,
        "without the lock file",
        '("ai_review.py", "ai_review.py.lock", "pr_rules.py")',
        '("ai_review.py", "pr_rules.py")',
    ),
    (OTHER, "without the diff", '"diff": digest(diff),', '"diff": digest(""),'),
    (
        OTHER,
        "one changed part is not enough",
        "for part, text in KEY_PARTS.items() if was[part] != now[part]]",
        "for part, text in KEY_PARTS.items() if was[part] != now[part]][1:]",
    ),
    (
        OTHER,
        "a review by another account keeps anything",
        "    if kept is not None:\n        return kept\n",
        "    return kept or 0\n",
    ),
]
# For test_ai_review_mutations_current.py: every original text still occurs once.
MUTATIONS = [(f"{path}: {name}", old, new) for path, name, old, new in FAULTS]


def main() -> int:
    # The runner of the older mutation check: a crash or an XPASS never counts as caught.
    spec = importlib.util.spec_from_file_location(
        "keep_runner", TESTS / "mutate_ai_review_keep_verdict.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("mutate_ai_review_keep_verdict.py is missing")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    runner.TESTS = (TEST,)
    source = (TESTS.parent / "ai_review.py").read_text()
    caught: dict[str, int] = {}
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp)
        (tree / "scripts" / "tests").mkdir(parents=True)
        shutil.copy(TESTS / TEST, tree / "scripts" / "tests" / TEST)
        for name in ("ai_review.py.lock", "pr_rules.py", "xfail_rules.py"):
            shutil.copy(TESTS.parent / name, tree / "scripts" / name)
        target = tree / "scripts" / "ai_review.py"
        target.write_text(source)
        failed, bad = runner.run(tree)
        if failed or bad:
            print(f"the unchanged code fails the tests: {failed or bad}")
            return 1
        for path, name, old, new in FAULTS:
            if source.count(old) != 1:
                print(f"NOT APPLIED  {path}: {name} (text found {source.count(old)}x)")
                continue
            target.write_text(source.replace(old, new))
            failed, bad = runner.run(tree)
            ok = bool(failed) and bad is None
            caught[path] = caught.get(path, 0) + ok
            why = bad or (f"{len(failed)} failed, e.g. {failed[0]}" if failed else "")
            print(f"{'caught' if ok else 'MISSED':12} {path}: {name}: {why}")
    total = sum(caught.values())
    print(f"{total}/{len(FAULTS)} faults caught; by path: {caught}")
    return 0 if total == len(FAULTS) and all(caught.get(p) for p in MANUAL_STEP) else 1


if __name__ == "__main__":
    sys.exit(main())
