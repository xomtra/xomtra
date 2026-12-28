#!/usr/bin/env python3
"""The record of a measurement (ADR 145 points 10-12 and 17).

    evaluation_record.py plan --pr 123 --commit <sha>   may this commit be measured?
    evaluation_record.py verify [--pr 123]              does the record cover this change?
    evaluation_record.py verify --optional ...          only if the change touches a record

``plan`` runs first in ``evaluation-measure.yml``: only the current commit of an open pull
request, once, and at most three commits of one branch; the branch must hold what ``main``
changed in the calculation. ``verify`` runs in the check ``evaluation`` when the results
differ: exactly one new file in ``docs/evaluation/results/``, equal to the artifact of a
successful run of that workflow on ``main``. The change must be the measured commit merged
into its base, plus the record, and the calculation the one that was measured.

Both run in a git checkout with the whole history whose ``HEAD^1`` is the base branch
(``plan``: ``HEAD``), with ``GITHUB_TOKEN`` and ``GITHUB_REPOSITORY``. The rules come from
the base branch.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import http.client
import io
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

CRITERIA = Path(__file__).with_name("evaluation_criteria.toml")
WORKFLOW = "evaluation-measure.yml"
RESULTS = "docs/evaluation/results/"
PAGE = "docs/analysis-evaluation.md"
ARTIFACT, RESULT = "evaluation-result", "result.json"
ATTEMPTS = 3
MAX_BYTES = 5_000_000
TITLE = re.compile(r"Measurement of #(\d+) at ([0-9a-f]{40})")
SHARD_JOB = "households"  # a run with one of these done has shown a result
RESULT_JOB = "measurement-result"

type Get = Callable[[str], Any]


class RecordError(Exception):
    """The commit may not be measured, or the record does not cover the change."""


def _request(url: str) -> bytes:
    if not url.startswith("https://api.github.com/"):
        raise RecordError(f"unexpected address {url}")
    req = urllib.request.Request(  # noqa: S310 - fixed https host
        url,
        headers={
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
            "Accept": "application/vnd.github+json",
        },
    )
    # the token must not follow the redirect of an artifact to its storage
    req.add_unredirected_header("Authorization", req.headers.pop("Authorization"))
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - fixed https host
            data: bytes = resp.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        raise RecordError(f"GitHub refused {url}: {e.code} {e.reason}") from e
    except (OSError, http.client.HTTPException) as e:
        raise RecordError(f"no whole answer from {url}: {type(e).__name__}") from e
    if len(data) > MAX_BYTES:
        raise RecordError(f"{url} is larger than {MAX_BYTES} bytes")
    return data


def get(path: str) -> Any:
    repo = os.environ["GITHUB_REPOSITORY"]
    try:
        return json.loads(_request(f"https://api.github.com/repos/{repo}/{path}"))
    except ValueError as e:
        raise RecordError(f"the answer to {path} is not JSON") from e


def download(url: str) -> bytes:
    return _request(url)


def git_bytes(*args: str) -> bytes:
    return subprocess.run(  # noqa: S603 - fixed program, no shell
        ["git", *args],  # noqa: S607
        check=True,
        capture_output=True,
    ).stdout


def git(*args: str) -> str:
    return git_bytes(*args).decode()


def git_fails(*args: str) -> bool:
    """Whether a command that answers by its exit code 0 or 1 says no."""
    done = subprocess.run(["git", *args], check=False, capture_output=True)  # noqa: S603, S607
    if done.returncode > 1:
        raise RecordError(f"git {args[0]} failed: {done.stderr.decode(errors='replace')}")
    return done.returncode == 1


def changed(old: str, new: str) -> dict[str, tuple[str, str]]:
    """Path -> its mode and content in ``old`` and in ``new``, where they differ. A
    renamed file is two paths."""
    fields = git("diff-tree", "-r", "-z", "--no-renames", old, new).split("\0")
    out = {}
    for meta, path in zip(fields[::2], fields[1::2], strict=False):
        mode_old, mode_new, blob_old, blob_new, _ = meta.lstrip(":").split(" ")
        out[path] = (f"{mode_old} {blob_old}", f"{mode_new} {blob_new}")
    return out


def calculation(
    paths: list[str] | set[str] | dict[str, Any], criteria: dict[str, Any]
) -> list[str]:
    """Those of ``paths`` a measurement depends on."""
    patterns = criteria["paths"] + criteria["measure"]["repeat_after"]
    return sorted(p for p in paths if any(fnmatch.fnmatchcase(p, x) for x in patterns))


def pages(fetch: Get, path: str, key: str = "") -> list[dict[str, Any]]:
    """Every entry of a list. An answer that lacks some is refused, never counted (ADR 163
    point 8); the lists under a key say how many there are."""
    out: list[dict[str, Any]] = []
    counts = set()
    for page in range(1, 11):
        answer = fetch(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        whole = answer if key and isinstance(answer, dict) else {}
        part = whole.get(key) if key else answer
        if not isinstance(part, list):
            raise RecordError(f"page {page} of {path} is not a list")
        out += part
        counts.add(json.dumps(whole.get("total_count")))
        if len(part) < 100:
            if key and whole.get("total_count") != len(out):
                raise RecordError(
                    f"{path} gave {len(out)} of {whole.get('total_count')} entries: try again"
                )
            # an entry that came or went meanwhile moves the others to another page
            ids = [x["id"] for x in out if "id" in x]
            if len(counts) > 1 or len(set(ids)) < len(ids):
                raise RecordError(f"{path} changed while it was read: try again")
            return out
    raise RecordError(f"more than {len(out)} entries under {path}")


def measured(fetch: Get) -> dict[int, tuple[int, str]]:
    """Run -> pull request and commit, of every measurement that showed a result in any of
    its attempts. A trial has another title and does not count, nor does a run of another
    branch or of a tag."""
    git("fetch", "--no-tags", "origin", "refs/heads/main")
    main_now = git("rev-parse", "FETCH_HEAD").strip()
    runs = pages(
        fetch, f"actions/workflows/{WORKFLOW}/runs?event=workflow_dispatch", "workflow_runs"
    )
    out = {}
    for run in runs:
        title = TITLE.fullmatch(run["display_title"])
        if not title or run["head_branch"] != "main" or not _within(run["head_sha"], main_now):
            continue
        if any(j["name"].startswith(SHARD_JOB) for j in finished(fetch, run["id"], "success")):
            out[run["id"]] = (int(title[1]), title[2])
    return out


def _within(commit: str, tip: str) -> bool:
    """Whether ``tip`` contains the commit; one that git does not know is not in it."""
    command = ["git", "merge-base", "--is-ancestor", commit, tip]
    return subprocess.run(command, check=False, capture_output=True).returncode == 0  # noqa: S603


def finished(fetch: Get, run_id: int | str, conclusion: str) -> list[dict[str, Any]]:
    """Jobs of all attempts of a run with this conclusion."""
    jobs = pages(fetch, f"actions/runs/{run_id}/jobs?filter=all", "jobs")
    return [j for j in jobs if j["conclusion"] == conclusion]


def attempts(fetch: Get, pr: int, before: dict[int, tuple[int, str]]) -> dict[int, str]:
    """Run -> commit, of the measurements of the pull request and of those that were closed
    unmerged from the same branch: a new number does not start a new count."""
    label = fetch(f"pulls/{pr}")["head"]["label"]
    branch = urllib.parse.quote(label, safe="")
    same = pages(fetch, f"pulls?state=all&head={branch}")
    if pr not in {p["number"] for p in same}:
        raise RecordError(f"the pull requests of {label} came without #{pr}: try again")
    # this list does not say how long it is, so a measured one that is not in it is asked for
    for number in sorted({n for n, _ in before.values()} - {p["number"] for p in same}):
        if fetch(f"pulls/{number}")["head"]["label"] == label:
            raise RecordError(f"the pull requests of {label} came without #{number}: try again")
    numbers = {pr} | {p["number"] for p in same if not p["merged_at"]}
    return {run: commit for run, (number, commit) in before.items() if number in numbers}


def plan(fetch: Get, pr: int, commit: str, *, trial: bool) -> None:
    info = fetch(f"pulls/{pr}")
    if info["state"] != "open" or info["base"]["ref"] != "main":
        raise RecordError(f"#{pr} is not an open pull request to main")
    if info["head"]["sha"] != commit:
        raise RecordError(f"#{pr} is at {info['head']['sha']}, not at {commit}")
    criteria = tomllib.loads(CRITERIA.read_text(encoding="utf-8"))
    common = git("merge-base", "HEAD", commit).strip()
    if missing := calculation(changed(common, "HEAD"), criteria):
        raise RecordError(
            f"main changed {', '.join(missing[:5])} since the branch left it: merge main first"
        )
    if trial:
        return
    before = measured(fetch)  # with an earlier attempt of this run, if it is started again
    if runs := [run for run, (_, done) in before.items() if done == commit]:
        raise RecordError(f"{commit} was measured in run {runs[0]}")
    if len(commits := set(attempts(fetch, pr, before).values())) >= ATTEMPTS:
        raise RecordError(
            f"#{pr} was measured {len(commits)} times: the change goes back to its design, "
            "and a new ADR names other seeds"
        )


def verify(
    fetch: Get, load: Callable[[str], bytes], pr: int | None, *, optional: bool = False
) -> str:
    """The description of the record that covers ``HEAD^1`` to ``HEAD``. ``optional``: the
    results are equal, so none is needed, but one that is there has to be genuine."""
    criteria = tomllib.loads(CRITERIA.read_text(encoding="utf-8"))
    change = changed("HEAD^1", "HEAD")
    records = [p for p in change if p.startswith(RESULTS)]
    if not records and optional:
        return "no record is needed"
    if not records:
        raise RecordError(
            f"no record in {RESULTS}: measure the change (docs/analysis-evaluation.md)"
        )
    new = re.fullmatch(re.escape(RESULTS) + r"([1-9]\d{0,19})\.json", records[0])
    if len(records) > 1 or not new or not change[records[0]][0].startswith("000000 "):
        raise RecordError(f"exactly one new file {RESULTS}<run>.json is needed, not {records}")
    record, run_id = records[0], new[1]

    run = fetch(f"actions/runs/{run_id}")
    title = TITLE.fullmatch(run["display_title"])
    repo = os.environ["GITHUB_REPOSITORY"]
    if (
        run["path"].split("@")[0] != f".github/workflows/{WORKFLOW}"
        or (run["event"], run["head_branch"]) != ("workflow_dispatch", "main")
        or run["head_repository"]["full_name"] != repo
        or (run["status"], run["conclusion"]) != ("completed", "success")
        or not title
    ):
        raise RecordError(f"run {run_id} is not a successful measurement started from main")
    # a tag can be called main, too
    if git_fails("merge-base", "--is-ancestor", run["head_sha"], "HEAD^1"):
        raise RecordError(f"run {run_id} did not run on a commit of main")
    if pr is not None and int(title[1]) != pr:
        raise RecordError(f"run {run_id} measured #{title[1]}")
    if any(j["name"] == RESULT_JOB for j in finished(fetch, run_id, "failure")):
        raise RecordError(f"run {run_id} failed before it was started again")
    commit = title[2]

    text = git_bytes("show", f"HEAD:{record}")
    if text != _artifact(fetch, load, run_id):
        raise RecordError(f"{record} is not the result of run {run_id}")
    result = json.loads(text)
    expected = {
        "pr": title[1],
        "head": commit,
        "base": run["head_sha"],
        "criteria": hashlib.sha256(CRITERIA.read_bytes()).hexdigest(),
        "first_seed": criteria["measure"]["first_seed"],
        "passed": True,
    }
    if wrong := [k for k, v in expected.items() if result.get(k) != v]:
        raise RecordError(f"{record} does not hold for this change: {', '.join(wrong)}")
    _same_code(commit, record, criteria)
    runs = attempts(fetch, int(title[1]), measured(fetch))
    if len(set(runs.values()) | {commit}) > ATTEMPTS:
        raise RecordError(f"#{title[1]} was measured more than {ATTEMPTS} times")
    named = set(re.findall(r"\d+", git("show", f"HEAD:{PAGE}")))
    if unnamed := sorted({run_id, *map(str, runs)} - named):
        raise RecordError(f"{PAGE} does not name run {', '.join(unnamed)}")

    return f"run {run_id} measured {commit} for #{title[1]}, every condition holds"


def _same_code(commit: str, record: str, criteria: dict[str, Any]) -> None:
    """``HEAD`` is the measured commit merged into ``HEAD^1``, plus the record, and nothing
    the calculation depends on came from ``HEAD^1`` since."""
    git("fetch", "--no-tags", "origin", commit)
    since = [p for p in changed(commit, "HEAD") if p not in (record, PAGE)]
    if again := calculation(since, criteria):
        raise RecordError(f"{', '.join(again[:5])} changed since {commit}: measure again")
    if git_fails("merge-tree", "--write-tree", "HEAD^1", commit):
        raise RecordError(f"{commit} does not merge into the base without a conflict")
    merged = git("merge-tree", "--write-tree", "HEAD^1", commit).split()[0]
    if late := sorted(changed(merged, "HEAD").keys() - {record, PAGE}):
        raise RecordError(f"{', '.join(late[:5])} changed in the branch after the measurement")


def _artifact(fetch: Get, load: Callable[[str], bytes], run_id: str) -> bytes:
    found = [
        a
        for a in pages(fetch, f"actions/runs/{run_id}/artifacts", "artifacts")
        if a["name"] == ARTIFACT
    ]
    if not found:
        raise RecordError(f"run {run_id} has no artifact {ARTIFACT}")
    newest = max(found, key=lambda a: a["id"])  # a re-run keeps those of the first attempt
    if newest["expired"]:
        raise RecordError(f"the artifact of run {run_id} has expired (kept for 90 days)")
    with zipfile.ZipFile(io.BytesIO(load(newest["archive_download_url"]))) as z:
        if z.namelist() != [RESULT] or z.getinfo(RESULT).file_size > MAX_BYTES:
            raise RecordError(f"unexpected content of the artifact of run {run_id}")
        return z.read(RESULT)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("command", choices=["plan", "verify"])
    parser.add_argument("--pr", type=int)
    parser.add_argument("--commit", default="")
    parser.add_argument("--trial", action="store_true")
    parser.add_argument("--optional", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "plan" and not (args.pr and re.fullmatch(r"[0-9a-f]{40}", args.commit)):
        parser.error("--pr and the full --commit are needed")
    try:
        if args.command == "verify":
            print(f"::notice::evaluation: {verify(get, download, args.pr, optional=args.optional)}")
            return 0
        plan(get, args.pr, args.commit, trial=args.trial)
    except RecordError as e:
        # a file name of the branch must not start a line, which could be a command
        print("::error::evaluation: " + "".join(c if c.isprintable() else "?" for c in str(e)))
        return 1
    except (AttributeError, LookupError, TypeError, ValueError, zipfile.BadZipFile) as e:
        # its text is of the answer, so only the kind is named
        print(f"::error::evaluation: an answer or a file has another form: {type(e).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
