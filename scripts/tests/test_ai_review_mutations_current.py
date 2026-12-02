"""The mutations of mutate_ai_review_decisions.py still find their text (PRCAT 1.4, 17.11).

The mutation check runs by hand; CI at least notices when a change of ai_review.py
leaves a mutation without the text it replaces. This file stays outside the mutation
run on purpose: it reads ai_review.py and would fail on every mutant by itself.
"""

import importlib.util
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def test_every_mutation_still_applies() -> None:
    spec = importlib.util.spec_from_file_location(
        "mutations_current", TESTS / "mutate_ai_review_decisions.py"
    )
    assert spec
    assert spec.loader
    mutations = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mutations)
    source = (TESTS.parent / "ai_review.py").read_text()
    stale = [name for name, old, _ in mutations.MUTATIONS if source.count(old) != 1]
    assert not stale, f"update these mutations to the current ai_review.py: {stale}"
