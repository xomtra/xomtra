"""Mutation check of test_release_green_main_negative.py (MOST 14.1 and 17.11).

Each mutation is a deliberate error in the green CI check of ``scripts/release.py``
(ADR 134), at least one on every path: HEAD, the run, its jobs, the required checks and
the API. The negative tests must catch every one. The script copies the repository to a
temporary tree, applies one mutation at a time and runs the tests there.

    uv run python scripts/tests/mutate_release_green_main.py

Exit status 0 when the unchanged code passes and every mutation is caught: at least
one test fails on an assertion, and no test errors or crashes.
"""

import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TEST = "test_release_green_main_negative.py"

# (name, original text, mutated text); the original must occur exactly once.
MUTATIONS = [
    # the command
    ("prepare without the check", "run = require_green_main()", 'run = "unchecked"'),
    (
        "pre-releases are not checked",
        "run = require_green_main()",
        'run = "rc" if version.prerelease else require_green_main()',
    ),
    (
        "the check runs after the files are written",
        "            run = require_green_main()\n",
        "            prepare(version, lock=False)\n            run = require_green_main()\n",
    ),
    (
        "an unexpected answer passes",
        "    except (KeyError, TypeError, ValueError, AttributeError) as err:\n"
        "        raise ReleaseError(\n"
        '            f"the CI of main is not verified, unexpected answer',
        "    except (KeyError, TypeError, ValueError, AttributeError) as err:\n"
        '        return "unknown"\n'
        "        raise ReleaseError(\n"
        '            f"the CI of main is not verified, unexpected answer',
    ),
    # path 1: HEAD
    ("any HEAD", "if sha != tip:", "if not tip:"),
    (
        "the tip is taken as HEAD",
        "    sha = _head()\n",
        '    sha = _api("git/ref/heads/main")["object"]["sha"]\n',
    ),
    ("HEAD of the current folder", '"rev-parse", "HEAD"], cwd=ROOT,', '"rev-parse", "HEAD"],'),
    ("a failed git is ignored", "if head.returncode != 0:", "if head.returncode < 0:"),
    # path 2: the run
    ("a run of any workflow", '(run["path"], run["event"]', '(CI_WORKFLOW, run["event"]'),
    ("a run of any event", 'run["event"], run["head_branch"]', '"push", run["head_branch"]'),
    ("a run of any branch", 'run["head_branch"], run["head_sha"])', '"main", run["head_sha"])'),
    ("a run of any commit", 'run["head_branch"], run["head_sha"])', 'run["head_branch"], sha)'),
    ("the oldest run", "run = max(runs,", "run = min(runs,"),
    ("the first run listed", 'max(runs, key=lambda r: int(r["id"]))', "runs[0]"),
    ("the run number as text", 'key=lambda r: int(r["id"])', 'key=lambda r: str(r["id"])'),
    ("an unfinished run", 'if run["status"] != "completed":', "if False:"),
    (
        "only a failed run is red",
        'if run["conclusion"] != "success":',
        'if run["conclusion"] == "failure":',
    ),
    # path 3: the jobs
    (
        "a skipped job is green",
        'for j in jobs if j["conclusion"] != "success"',
        'for j in jobs if j["conclusion"] not in ("success", "skipped")',
    ),
    (
        "a job without a conclusion is green",
        'for j in jobs if j["conclusion"] != "success"',
        'for j in jobs if j["conclusion"] not in ("success", None)',
    ),
    (
        "publish is not looked at",
        'for j in jobs if j["conclusion"] != "success"',
        'for j in jobs if j["conclusion"] != "success" and "publish" not in j["name"]',
    ),
    ("only the first page of a list", "        items += found\n", "        return found\n"),
    ("no publish job", 'if not any(name.startswith("publish (")', 'if any(name == "publish ("'),
    # path 4: the required checks
    ("a missing required check", "name not in green or app not in", "app not in"),
    ("the app of a check", " or app not in (None, GITHUB_ACTIONS_APP)", ""),
    ("no required checks", "    if not required:\n", "    if False:\n"),
    (
        "only the first ruleset",
        'in _api_pages("rules/branches/main")\n',
        'in _api("rules/branches/main?per_page=1")\n',
    ),
    (
        "a required check is taken as one of pull requests",
        '{"ai-review", "leak-scan", "pr-rules"}',
        '{"ai-review", "leak-scan", "pr-rules", "trivy"}',
    ),
    # path 5: the API
    (
        "an unreadable answer is empty",
        "    except (OSError, http.client.HTTPException, ValueError) as err:\n",
        "    except ValueError:\n        return []\n"
        "    except (OSError, http.client.HTTPException) as err:\n",
    ),
    (
        "a failed later page ends the list",
        "        answer = _api(f",
        "        if page > 1:\n"
        "            try:\n"
        "                _api(f\"{path}{'&' if '?' in path else '?'}per_page=100&page={page}\")\n"
        "            except ReleaseError:\n"
        "                return items\n"
        "        answer = _api(f",
    ),
    (
        "a list without an end is complete",
        "        items += found\n    raise ReleaseError(",
        "        items += found\n    return items\n    raise ReleaseError(",
    ),
    (
        "a list shorter than its count",
        'if key and answer["total_count"]',
        'if False and answer["total_count"]',
    ),
    ("a redirect is followed", "if source != request.full_url:", "if not source:"),
    ("a redirect takes the token", "request.add_unredirected_header(", "request.add_header("),
    ("no time limit", "timeout=30", "timeout=None"),
    (
        "the token is in the message",
        "GitHub API {path}: {err} (nothing",
        "GitHub API {path} {request.unredirected_hdrs}: {err} (nothing",
    ),
]


def run(tree: Path) -> tuple[list[str], str | None]:
    """The tests that failed on an assertion, and why the run is not usable (None if it
    is). An XPASS of a strict xfail is no assertion failure and never counts as catching."""
    report = tree / "report.xml"
    report.unlink(missing_ok=True)
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    test = tree / "scripts" / "tests" / TEST
    subprocess.run(  # noqa: S603 - fixed command, own temporary tree
        [*cmd, f"--junitxml={report}", str(test)], cwd=tree, capture_output=True, check=False
    )
    if not report.exists():
        return [], "no report (collection failed)"
    failed: list[str] = []
    bad = None
    cases = list(ET.parse(report).getroot().iter("testcase"))  # noqa: S314 - our own report
    for case in cases:
        name = case.get("name", "?")
        if case.find("error") is not None:
            bad = f"error in {name}"
        for failure in case.findall("failure"):
            message = failure.get("message") or ""
            if "XPASS" in message + (failure.text or ""):
                continue
            if message.startswith(("AssertionError", "assert")):
                failed.append(name)
            else:
                bad = f"crash in {name}: {message[:80]}"
    return failed, bad if cases else "no tests collected"


def main() -> int:
    source = (REPO / "scripts" / "release.py").read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / "repo"
        skipped = shutil.ignore_patterns(".git", ".venv", "node_modules", "__pycache__", ".*_cache")
        shutil.copytree(REPO, tree, ignore=skipped)
        target = tree / "scripts" / "release.py"
        failed, bad = run(tree)
        if failed or bad:
            print(f"the unchanged code fails the tests: {failed or bad}")
            return 1
        missed = 0
        for name, old, new in MUTATIONS:
            if source.count(old) != 1:
                # The code moved on: an out-of-date mutation fails the check, never passes.
                print(f"NOT APPLIED  {name} (text found {source.count(old)}x)")
                missed += 1
                continue
            target.write_text(source.replace(old, new), encoding="utf-8")
            failed, bad = run(tree)
            caught = bool(failed) and bad is None
            missed += not caught
            why = bad or (f"{len(failed)} failed, e.g. {failed[0]}" if failed else "nothing failed")
            print(f"{'caught' if caught else 'MISSED':12} {name}: {why}", flush=True)
    print(f"{len(MUTATIONS) - missed}/{len(MUTATIONS)} mutations caught")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
