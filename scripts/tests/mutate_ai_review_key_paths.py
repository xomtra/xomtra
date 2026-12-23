"""Seeded faults for the AI review once per commit (ADR 143; MOST 2.2.1, 14.1 "Relaxing,
removing and automating" point 3, and 17.11): ``test_ai_review_key_paths_negative.py``.

Written by a session other than the author of PR #344. Each fault breaks one path of the
manual step of ADR 134 point 2E as ADR 143 leaves it (text, model or effort, incomplete
run), or another rule of ADR 143, in a temporary copy of ``scripts/ai_review.py``.

    uv run python scripts/tests/mutate_ai_review_key_paths.py

Exit status 0 when the unchanged code passes and every fault is caught by a failed
assertion. The faults run side by side, each in a tree of its own.
"""

import importlib.util
import os
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TESTS = Path(__file__).resolve().parent
TEST = "test_ai_review_key_paths_negative.py"
GITHUB, TEXT = "a change of .github/", "the text of the PR"
MODEL, PARTIAL, OTHER = "the model or effort", "an incomplete run", "the rest of the key"
OUTAGE, READERS = "an outage after a high finding", "two readers"

# (path, name, original text, faulty text); the original must occur exactly once.
FAULTS = [
    (
        GITHUB,
        "the verdict is kept anyway",
        " or has(labels, SKIP_LABEL) or changes_github(repo, number):",
        " or has(labels, SKIP_LABEL):",
    ),
    (
        GITHUB,
        "a review by another account keeps it",
        "    blocked = changes_github(repo, number)\n",
        "    blocked = None\n",
    ),
    (GITHUB, "workflows only", 'name.startswith(".github/")', 'name.startswith(".github/work")'),
    (
        GITHUB,
        "a moved file is not seen",
        'for name in (f["filename"], f.get("previous_filename") or ""):\n'
        '                if name.startswith(".github/"):',
        'for name in (f["filename"],):\n                if name.startswith(".github/"):',
    ),
    (
        GITHUB,
        "the first page of the files only",
        '        files = listing(f"/repos/{repo}/pulls/{number}/files")\n',
        '        files = github("GET", f"/repos/{repo}/pulls/{number}/files?page=1")\n',
    ),
    (
        GITHUB,
        "an unreadable list of files is fine",
        'return f"the list of its files could not be read ({type(err).__name__})"',
        "return None",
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
        '(pr.get("body") or "")[:60000], labels]',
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
        "a cancelled or unfinished run counts",
        'if not done or last.get("conclusion") not in ("success", "failure"):',
        'if last.get("conclusion") not in ("success", "failure", None, "cancelled", "timed_out"):',
    ),
    (
        PARTIAL,
        "a queued run is not the newest",
        'return max(runs, key=lambda r: r.get("started_at") or "~", default={})',
        'return max(runs, key=lambda r: r.get("started_at") or "", default={})',
    ),
    (
        PARTIAL,
        "the newest full run instead of the newest run",
        ' if own not in (r.get("details_url") or "")]\n',
        ' if own not in (r.get("details_url") or "")'
        ' and r.get("conclusion") in ("success", "failure")'
        " and model_verdict(repo, r)]\n",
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
    (
        OUTAGE,
        "it passes",
        "blocked = blocked or known_high(repo, number, pr)",
        "blocked = blocked or None",
    ),
    (
        OUTAGE,
        "the newest run decides, with or without a verdict",
        "            if found and (found[0] or not foreign_base(repo, number, pr, run)):\n"
        "                return",
        "            if True:\n                found = found or (0, '')\n                return",
    ),
    (
        OUTAGE,
        "the oldest verdict decides",
        'key=lambda r: r.get("started_at") or "~", reverse=True)',
        'key=lambda r: r.get("started_at") or "~")',
    ),
    (
        OUTAGE,
        "unreadable earlier runs are fine",
        'return f"its earlier reviews could not be read ({type(err).__name__})"',
        "return None",
    ),
    (
        READERS,
        "one reader",
        "reads = STRICT_READS if is_strict(repo, number, labels) else 1",
        "reads = 1",
    ),
    (
        READERS,
        "only for the label",
        "reads = STRICT_READS if is_strict(repo, number, labels) else 1",
        'reads = STRICT_READS if has(labels, "security") else 1',
    ),
    (READERS, "one after the other", "max_workers=reads", "max_workers=1"),
    (
        READERS,
        "the findings of the first only",
        "**{name: [item for r in results for item in r[name]] for name in lists},",
        "**{name: first[name] for name in lists},",
    ),
    (
        READERS,
        "one line acknowledges any number of findings",
        "                lines.remove(m)\n",
        "",
    ),
    (
        READERS,
        "a reader that fails is left out",
        "return merge(list(pool.map(review, [prompt(pr, diff) for _ in range(reads)])))",
        "jobs = [pool.submit(review, prompt(pr, diff)) for _ in range(reads)]\n"
        "        done = [j.result() for j in jobs if not j.exception()]\n"
        "        return merge(done or [jobs[0].result()])",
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

    def check(code: str) -> tuple[list[str], str | None]:
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            (tree / "scripts" / "tests").mkdir(parents=True)
            shutil.copy(TESTS / TEST, tree / "scripts" / "tests" / TEST)
            for name in ("ai_review.py.lock", "pr_rules.py", "xfail_rules.py"):
                shutil.copy(TESTS.parent / name, tree / "scripts" / name)
            (tree / "scripts" / "ai_review.py").write_text(code)
            failed, bad = runner.run(tree)
            return failed, bad

    failed, bad = check(source)
    if failed or bad:
        print(f"the unchanged code fails the tests: {failed or bad}")
        return 1
    stale = [f"{path}: {name}" for path, name, old, _ in FAULTS if source.count(old) != 1]
    if stale:
        print(f"NOT APPLIED, update to the current ai_review.py: {stale}")
        return 1
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 1) as pool:
        results = list(pool.map(check, [source.replace(old, new) for _, _, old, new in FAULTS]))
    total = 0
    for (path, name, _, _), (failed, bad) in zip(FAULTS, results, strict=True):
        ok = bool(failed) and bad is None
        total += ok
        why = bad or (f"{len(failed)} failed, e.g. {failed[0]}" if failed else "")
        print(f"{'caught' if ok else 'MISSED':7} {path}: {name}: {why}")
    print(f"{total}/{len(FAULTS)} faults caught")
    return 0 if total == len(FAULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
