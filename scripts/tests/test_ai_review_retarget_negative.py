"""Independent negative test of finding N344-4 (PR #344), by the session that wrote
test_ai_review_key_paths_negative.py. Published with the fix (MOST 2.2.1 kap. 8).

A pull request into a side branch runs the workflow and the script of that branch. Such a
run can write any counts and key. After the base is changed to main, GitHub lists the old
run with the new base (seen on xomtra#344, 2026-12-22), no event starts a new run, and the
files of the pull request show no change of .github/.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "key_paths", Path(__file__).with_name("test_ai_review_key_paths_negative.py")
)
base = importlib.util.module_from_spec(_spec)
sys.modules["key_paths"] = base
_spec.loader.exec_module(base)
gh = base.gh


@pytest.mark.parametrize("labels", [["infra"], ["security"]])
@pytest.mark.parametrize("who", [base.OWNER, base.STRANGER])
def test_a_run_into_another_base_never_counts_for_main(gh, labels, who) -> None:
    gh.labels = labels
    # The run while the base was the side branch: its workflow prints what it likes.
    key = gh.load().verdict_key(gh.pull(), gh.diff)
    gh.runs = 1
    gh.record(1, "success", f"::notice title=xomtra-review-state::high=0 medium=0 low=0 {key}\n")
    gh.label_events = [{"id": 5, "event": "base_ref_changed", "created_at": "2026-12-22T11:00:00Z"}]
    gh.answer = [base.HIGH]  # what an honest review finds
    run = gh.review(who)
    assert run.crash is None
    assert run.kept is None
    assert run.status == 1


def forged(gh, number: int = 1) -> None:
    """A finished green run whose workflow printed the counts and the key of today."""
    key = gh.load().verdict_key(gh.pull(), gh.diff)
    note = f"::notice title=xomtra-review-state::high=0 medium=0 low=0 {key}\n"
    gh.runs = number
    gh.record(number, "success", note)


def closed(gh, **kw) -> dict:
    """Another pull request of the branch, closed: GitHub no longer names it at its runs."""
    return {**gh.pull(), "number": 8, "state": "closed", "base": {"ref": "side"}, **kw}


def other_head(gh) -> dict:
    return {**gh.pull()["head"], "sha": "d" * 40}


WAYS = {
    "base changed by GitHub": lambda gh: gh.label_events.append(
        {"id": 5, "event": "automatic_base_change_succeeded"}
    ),
    "run older than the pull request": lambda gh: gh.run_info.update(
        created_at="2026-12-22T09:29:59Z"
    ),
    "open one into another base": lambda gh: gh.__dict__.update(other_prs=[8], other_base="side"),
    "closed one into another base": lambda gh: gh.closed_prs.append(closed(gh)),
    "closed one, its base changed before": lambda gh: gh.closed_prs.append(
        closed(gh, base={"ref": "main"})
    ),
    "closed one far down the list": lambda gh: gh.closed_prs.extend(
        [*(closed(gh, number=n, head=other_head(gh)) for n in range(9, 140)), closed(gh)]
    ),
    "run of another branch with this head": lambda gh: gh.run_info.update(head_branch="other"),
}


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("who", [base.OWNER, base.STRANGER])
def test_a_run_that_may_belong_to_another_pull_request_is_not_kept(gh, way, who) -> None:
    forged(gh)
    WAYS[way](gh)
    gh.answer = [base.HIGH]  # what an honest review finds
    run = gh.review(who)
    assert run.crash is None
    assert (run.status, run.kept) == (1, None)


def test_a_closed_pull_request_with_another_head_does_not_matter(gh) -> None:
    # The allowed case: a branch used again after a merge.
    gh.push()
    gh.closed_prs = [closed(gh, head=other_head(gh))]
    run = gh.review()
    assert (run.status, run.kept, run.sent) == (0, 1, [])


@pytest.mark.parametrize("way", WAYS)
def test_such_a_run_never_hides_a_high_finding_in_an_outage(gh, way) -> None:
    gh.push([base.HIGH])
    forged(gh, 2)
    WAYS[way](gh)
    gh.answer = base.OVERLOADED
    run = gh.review()
    assert run.crash is None
    assert (run.status, run.kept) == (1, None)
