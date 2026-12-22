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
