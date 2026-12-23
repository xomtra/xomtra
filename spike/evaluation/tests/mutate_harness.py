"""Seeded faults of the ledger and the harness: does an independent test see each one?

    uv run python spike/evaluation/tests/mutate_harness.py

Works on a copy of ``spike/``. Ends with 1 when a fault survives or no longer applies.
"""

import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).parents[3]
BUDGET, HARNESS = "spike/evaluation/budget.py", "spike/evaluation/harness.py"
TESTS = {
    BUDGET: "spike/evaluation/tests/test_budget_negative.py",
    HARNESS: "spike/evaluation/tests/test_harness_negative.py",
}
FAULTS = [
    (BUDGET, "> self._limits[phase]", "> self._total"),
    (BUDGET, "> self._limits[phase]", ">= self._limits[phase]"),
    (BUDGET, "or self.spent() + highest > self._total", ""),
    (BUDGET, "(budget.total - budget.reserve)", "budget.total"),
    (BUDGET, "self.spent(phase) + highest", "self.spent(phase)"),
    (BUDGET, "self._write(number, phase, highest)", "self._apply(number, phase, highest)"),
    (BUDGET, "            os.fsync(file.fileno())\n", ""),
    (BUDGET, 'open("a"', 'open("w"'),
    (BUDGET, "self._write(number, self._entries[number][0], amount)", "pass"),
    (BUDGET, "self._entries[number][0], amount)", '"pilot", amount)'),
    (BUDGET, "phase not in self._limits or", ""),
    (BUDGET, "number > len(self._entries)", "False"),
    (BUDGET, "if path.exists():", "if path.is_file():"),
    (BUDGET, "usage.prompt > LONG_PROMPT", "False"),
    (BUDGET, "self.input + self.cache_read + self.cache_write", "self.input"),
    (BUDGET, "(100, 500, 10, 125)", "(100, 500, 10, 0)"),
    (HARNESS, "if not grant.tools <= set(listed) <=", "if not set(listed) <="),
    (HARNESS, "set(listed) <= grant.tools | {ALWAYS_LISTED}:", "set(listed):"),
    (HARNESS, "for name in sorted(grant.tools)", "for name in sorted(listed)"),
    (HARNESS, 'cache_mode="bypass"', ""),
    (HARNESS, "sha(client.instructions)", "sha(None)"),
    (HARNESS, "if others & set(", "if False and set("),
    (HARNESS, "if not views or not views <= grant.views:", "if not views <= grant.views:"),
    (HARNESS, "if not views or not views <= grant.views:", "if not views:"),
    (HARNESS, "in sorted(known_views - grant.views):", "in ():"),
    (HARNESS, "in sorted(known_views - grant.views):", "in sorted(known_views - grant.views)[1:]:"),
    (HARNESS, "if name not in branch.grant.tools or", "if"),
    (HARNESS, "name not in branch.grant.tools", "str(name).strip() not in branch.grant.tools"),
    (HARNESS, "or not isinstance(arguments, dict)", ""),
    (HARNESS, 'raise RunInvalid("a query read', 'print("a query read'),
    (HARNESS, "text, failed = str(err), True", "raise"),
    (HARNESS, '"tool_use_id": block.get("id")', '"tool_use_id": "t1"'),
    (HARNESS, '"is_error": failed', '"is_error": False'),
    (HARNESS, "prompt + request.max_output > limits", "prompt > limits"),
    (HARNESS, "max_output > limits.context_tokens", "max_output >= limits.context_tokens"),
    (HARNESS, "Usage(output=request.max_output, cache_write=prompt)", "Usage(cache_write=prompt)"),
    (HARNESS, "cache_write=prompt)", "cache_read=prompt)"),
    (HARNESS, "ledger.reserve(phase, highest)", 'ledger.reserve("pilot", highest)'),
    (HARNESS, "ledger.settle(number, price)", "pass"),
    (HARNESS, "        run.nano_usd += highest  # what counts", "        # what counts"),
    (HARNESS, "        if not uses:", "        if not uses or len(response.content) > len(uses):"),
    (HARNESS, "run.calls + len(uses) > limits", "run.calls > limits"),
    (HARNESS, "run.calls + len(uses) > limits", "run.calls + len(uses) >= limits"),
    (HARNESS, "        run.calls += len(uses)\n", ""),
    (HARNESS, "except ModelError:", "except ZeroDivisionError:"),
    (HARNESS, 'end, reply = "timeout", None', "raise"),
    (HARNESS, "Request(PROMPT,", "Request(PROMPT + str(run.messages[-1]),"),
]


def survives(fault: tuple[str, str, str]) -> str | None:
    name, old, new = fault
    source = (ROOT / name).read_text("utf-8")
    if source.count(old) != 1:
        return f"does not apply: {old!r}"
    with tempfile.TemporaryDirectory() as folder:
        ignore = shutil.ignore_patterns("__pycache__")
        shutil.copytree(ROOT / "spike", Path(folder, "spike"), ignore=ignore)
        shutil.copytree(ROOT / "docs/evaluation", Path(folder, "docs/evaluation"))
        Path(folder, name).write_text(source.replace(old, new), encoding="utf-8")
        Path(folder, "pytest.ini").write_text("[pytest]\nasyncio_mode = auto\npythonpath = .\n")
        test = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", TESTS[name]]
        done = subprocess.run(test, cwd=folder, capture_output=True, text=True, check=False)  # noqa: S603
    # 1: a test failed. Anything else (0 passed, 2 to 5 broken) says nothing about the fault.
    return None if done.returncode == 1 else f"exit {done.returncode}: {old!r} -> {new!r}"


def main() -> int:
    with ThreadPoolExecutor(4) as pool:
        left = [text for text in pool.map(survives, FAULTS) if text]
    print(f"{len(FAULTS) - len(left)} of {len(FAULTS)} faults seen", *left, sep="\n")
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())
