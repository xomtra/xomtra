"""No test of the suite is skipped without a condition of its own.

A hook of one directory sees the tests of the whole run. The one of the Home Assistant
tests once skipped every test with a certain word in its name, security tests among them,
and CI stayed green. This file avoids that word in the names of its own tests on purpose:
the same mistake would skip them too.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NEEDS_HA = "packages/hacore/tests/contract/"
PLUGIN = """
import json, os, pathlib

def pytest_collection_finish(session):
    skipped = [i.nodeid for i in session.items if any(i.iter_markers("skip"))]
    pathlib.Path(os.environ["SKIPPED_OUT"]).write_text(json.dumps(skipped), "utf-8")
"""


def test_only_the_tests_that_need_home_assistant_are_skipped_outright(tmp_path: Path) -> None:
    (tmp_path / "list_skipped.py").write_text(PLUGIN, "utf-8")
    out = tmp_path / "skipped.json"
    env = {k: v for k, v in os.environ.items() if k != "XOMTRA_CONTRACT_HA_URL"}
    env |= {"PYTHONPATH": str(tmp_path), "SKIPPED_OUT": str(out)}
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-qq", "-p", "list_skipped"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-2000:]
    skipped = [nodeid.split("::")[0] for nodeid in json.loads(out.read_text("utf-8"))]
    # Without Home Assistant its own tests are skipped, so the list is not empty by mistake.
    assert [file for file in skipped if file.startswith(NEEDS_HA)]
    assert sorted({file for file in skipped if not file.startswith(NEEDS_HA)}) == []
