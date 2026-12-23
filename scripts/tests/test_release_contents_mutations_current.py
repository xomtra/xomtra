"""The faults of mutate_release_contents.py still find their text (17.11).

They are run by hand; CI at least notices when a change leaves one without the text it
replaces. In a file of its own: it would fail on every fault by itself.
"""

import importlib.util
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def test_every_fault_still_applies() -> None:
    spec = importlib.util.spec_from_file_location(
        "release_contents_faults", TESTS / "mutate_release_contents.py"
    )
    assert spec
    assert spec.loader
    faults = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(faults)
    root = TESTS.parents[1]
    stale = [
        f"{file}: {name}"
        for file, name, old, _ in faults.FAULTS
        if (root / file).read_text(encoding="utf-8").count(old) != 1
    ]
    assert not stale, f"update these faults to the current text: {stale}"
