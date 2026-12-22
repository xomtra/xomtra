"""The mutations of mutate_ai_review_decisions.py still find their text (PRCAT 1.4, 17.11).

The mutation check runs by hand; CI at least notices when a change of ai_review.py
leaves a mutation without the text it replaces. This file stays outside the mutation
run on purpose: it reads ai_review.py and would fail on every mutant by itself.
"""

import importlib.util
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent


@pytest.mark.parametrize(
    "script",
    [
        "mutate_ai_review_decisions.py",
        "mutate_ai_review_keep_verdict.py",
        "mutate_ai_review_key_paths.py",
    ],
)
def test_every_mutation_still_applies(script: str) -> None:
    spec = importlib.util.spec_from_file_location(
        f"mutations_current_{script[:-3]}", TESTS / script
    )
    assert spec
    assert spec.loader
    mutations = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mutations)
    source = (TESTS.parent / "ai_review.py").read_text()
    stale = [name for name, old, _ in mutations.MUTATIONS if source.count(old) != 1]
    assert not stale, f"update these mutations to the current ai_review.py: {stale}"
