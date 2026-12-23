"""Seeded faults of the ledger, the harness and the runner: does an independent test see each one?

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
HOME = "spike/evaluation/home.py"
BUDGET, HARNESS = "spike/evaluation/budget.py", "spike/evaluation/harness.py"
RUNNER = "spike/evaluation/runner.py"
TESTS = {
    HOME: "spike/evaluation/tests/test_home_negative.py",
    BUDGET: "spike/evaluation/tests/test_budget_negative.py",
    HARNESS: "spike/evaluation/tests/test_harness_negative.py",
    RUNNER: "spike/evaluation/tests/test_runner_negative.py",
}
FOUND = [
    "spike/evaluation/tests/test_findings_362.py",
    "spike/evaluation/tests/test_findings_368.py",
    "spike/evaluation/tests/test_findings_370.py",
    "spike/evaluation/tests/test_runner.py",
]
LIMIT = "self.spent(phase) + more > self._limits[phase]"
TOTAL = " or self.spent() + more > self._total"
WHOLE = "whole = type(number) is int and type(amount) is int"
NEW_PRICE = "self._entries[number][::2] == (phase, False)"
TABLES = "FROM duckdb_tables() \"\n        \"WHERE database_name = 'lake'"
FAULTS = [
    (HOME, "sum(md5_number_lower(r::VARCHAR)::HUGEINT)::VARCHAR", "0"),
    (HOME, "sum(md5_number_lower(r::VARCHAR)::HUGEINT)", "first(md5_number_lower(r::VARCHAR))"),
    (HOME, "md5_number_lower(r::VARCHAR)", "md5_number_lower(lower(r::VARCHAR))"),
    (HOME, TABLES, f"{TABLES} AND estimated_size > 0"),
    (HOME, TABLES, f"{TABLES} AND schema_name = 'silver'"),
    (HOME, TABLES, f"{TABLES} AND schema_name <> 'other'"),
    (HOME, TABLES, f"{TABLES} AND table_name <> 'states'"),
    (HOME, TABLES, f"{TABLES} AND table_name <> 'finding_weekly'"),
    (HOME, TABLES, f"{TABLES} AND table_name <> 'registry_current'"),
    (HOME, TABLES, f"{TABLES} AND table_name <> 'statistics_meta'"),
    (HOME, "\"WHERE database_name = 'lake' AND NOT internal", '"WHERE internal'),
    (HOME, 'if name.upper().startswith("XOMTRA_")', 'if name.startswith("XOMTRA_")'),
    (HOME, 'if name.upper().startswith("XOMTRA_")', 'if name.upper().startswith("XOMTRA_AU")'),
    (HOME, "            guidelines=Guidelines(None),\n", ""),
    (HOME, "            reader_filter=CachedReaderFilter(None),\n", ""),
    (HOME, "        lockdown(con, [])\n", ""),
    (HOME, "with lake(household()) as con:", "with lake(household(30)) as con:"),
    (HOME, "con.execute(\"SET TimeZone = 'UTC'\")  # refused", "pass  # refused"),
    (BUDGET, LIMIT, "self.spent(phase) + more > self._total"),
    (BUDGET, LIMIT, "self.spent(phase) + more >= self._limits[phase]"),
    (BUDGET, LIMIT, "self.spent(phase) > self._limits[phase]"),
    (BUDGET, TOTAL, ""),
    (BUDGET, "(budget.total - budget.reserve)", "budget.total"),
    (BUDGET, "self._write(file, number, phase, highest)", "self._apply(number, phase, highest)"),
    (BUDGET, "    os.fsync(file.fileno())\n", ""),
    (BUDGET, "            self._write(file, number, phase, amount)\n", ""),
    (BUDGET, "phase = self._entries[number][0]", 'phase = "pilot"'),
    (BUDGET, "or phase not in self._limits", ""),
    (BUDGET, "or amount < 0", ""),
    (BUDGET, WHOLE, "whole = type(number) is int"),
    (BUDGET, WHOLE, "whole = type(amount) is int"),
    (BUDGET, WHOLE, "whole = isinstance(number, int) and isinstance(amount, int)"),
    (BUDGET, "if number == len(self._entries):", "if number >= len(self._entries):"),
    (BUDGET, "elif 0 <= number < len(self._entries) and", "elif number < len(self._entries) and"),
    (BUDGET, NEW_PRICE, "self._entries[number][0] == phase"),
    (BUDGET, NEW_PRICE, "not self._entries[number][2]"),
    (BUDGET, "            fcntl.flock(file, fcntl.LOCK_EX)\n", ""),
    (BUDGET, "fcntl.LOCK_EX", "fcntl.LOCK_SH"),
    (BUDGET, "if header != json.dumps(HEADER):", "if header and header != json.dumps(HEADER):"),
    (BUDGET, 'self._path.open("r+"', 'self._path.open("a+"'),
    (BUDGET, 'path.open("x"', 'path.open("w"'),
    (BUDGET, "            if self._passed(phase):\n", "            if False:\n"),
    (BUDGET, "min(counts) >= 0 and", ""),
    (BUDGET, "self.prompt > 0 and", ""),
    (BUDGET, "and self.output > 0", ""),
    (BUDGET, "usage.prompt > LONG_PROMPT", "False"),
    (BUDGET, "self.input + self.cache_read + self.cache_write", "self.input"),
    (BUDGET, "(100, 500, 10, 125)", "(100, 500, 10, 0)"),
    (HARNESS, "if not grant.tools <= set(listed) <=", "if not set(listed) <="),
    (HARNESS, "set(listed) <= grant.tools | {ALWAYS_LISTED}:", "set(listed):"),
    (HARNESS, "for name in sorted(grant.tools)", "for name in sorted(listed)"),
    (HARNESS, 'cache_mode="bypass"', ""),
    (HARNESS, "sha(client.instructions)", "sha(None)"),
    (HARNESS, "if named := foreign & set(", "if named := set() & set("),
    (HARNESS, "json.dumps(tool)", 'str(tool["description"])'),
    (HARNESS, " | {ADMIN_TOOL} | known_views", " | known_views"),
    (HARNESS, " | {ADMIN_TOOL} | known_views", " | {ADMIN_TOOL}"),
    (HARNESS, "if views != grant.views:", "if not views <= grant.views:"),
    (HARNESS, "if views != grant.views:", "if not views >= grant.views:"),
    (HARNESS, "in sorted(known_views | grant.views):", "in sorted(grant.views):"),
    (HARNESS, "in sorted(known_views | grant.views):", "in sorted(known_views - grant.views)[1:]:"),
    (HARNESS, "if REFUSAL not in str(err):", "if False:"),
    (HARNESS, 'result.get("views", {None})', 'result.get("views", [])'),
    (HARNESS, "read = _names(result)", "pass"),
    (HARNESS, "if kind not in BLOCKS:", "if False:"),
    (HARNESS, 'not isinstance(block.get("text"), str)', "False"),
    (HARNESS, 'if response.stop not in {"end_turn", "tool_use"}:', "if False:"),
    (HARNESS, "        _check(response)\n", ""),
    (HARNESS, "if not response.usage.possible:", "if False:"),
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
    (RUNNER, "criteria, test=False)", "criteria, test=True)"),
    (RUNNER, "if {q.source for q in known.questions} != {setup.source}:", "if False:"),
    (RUNNER, 'if start["instance"].get("data") != known.data:', "if False:"),
    (RUNNER, "if record is None:", "if True:"),
    (RUNNER, "in COUNTED}) == 1:", "in COUNTED}) == 0:"),
    (RUNNER, "if not price_usd > 0:", "if price_usd <= 0:"),
    (RUNNER, "if not price_usd > 0:", "if price_usd != price_usd:"),
    (RUNNER, "if ledger.budget != criteria.budget_usd:", "if False:"),
    (RUNNER, "    ledger.refresh()\n", ""),
    (RUNNER, "OUTAGE = (OSError, MCPError)", "OUTAGE = (OSError, MCPError, RuntimeError)"),
    (RUNNER, "asdict(now) if now else None", "None"),
    (RUNNER, "<= allowed or", "& allowed == set() or"),
    (RUNNER, " or len(set(names)) != len(names)", ""),
    (RUNNER, "*PILOT.get(setup.source, set())", "*PILOT['E-HA'], 'A0'"),
    (RUNNER, "if model.name != criteria.model.id:", "if False:"),
    (RUNNER, "if setup.repetitions < 1:", "if setup.repetitions < 0:"),
    (RUNNER, "    if wrong:\n", "    if len(wrong) > 1:\n"),
    (RUNNER, 'ledger.spent("pilot") + planned', "planned"),
    (RUNNER, "planned * price_usd", "len(known.questions) * price_usd"),
    (RUNNER, "async with branch.client.new() as client:", "async with branch.client as client:"),
    (RUNNER, "branch.grant, KNOWN_VIEWS)", "branch.grant, branch.grant.views)"),
    (RUNNER, '{"instance": dict(opened.place.instance())}', '{"instance": {"data": "made"}}'),
    (
        RUNNER,
        "    start = await fingerprints(opened)\n",
        "    start = {'instance': place.instance()}\n",
    ),
    (RUNNER, "if await fingerprints(opened) != start:", "if False:"),
    (RUNNER, "range(1, setup.repetitions + 1)", "range(1, 2)"),
    (RUNNER, ".shuffle(order)", ".random()"),
    (RUNNER, "random.Random(setup.seed)", "random.Random()"),
    (
        RUNNER,
        "except Exception as error:",
        "except (BudgetExceeded, RunInvalid) as error:",
    ),
    (
        RUNNER,
        "        else:\n            results = summary(",
        "        if answers:\n            results = summary(",
    ),
    (RUNNER, '"valid": problem is None', '"valid": True'),
    (RUNNER, "(ledger.spent() - before)", "ledger.spent()"),
    (RUNNER, "grade(question, transcript.reply)", "transcript.reply is not None"),
    (RUNNER, "if now.retries == criteria", "if now.retries > criteria"),
    (RUNNER, "if now.retries == criteria", "if now.retries >= 0 * criteria"),
    (RUNNER, "            now.retries += 1\n", "            pass\n"),
    (RUNNER, "right, now.retries, transcript", "right, 0, transcript"),
    (RUNNER, "(a.branch, a.question) == (name, q.id)", "a.question == q.id"),
    (RUNNER, "if q.type in COUNTED]", "]"),
    (RUNNER, "type in CANNOT]", "type == 8]"),
    (RUNNER, "type not in CANNOT]", "type in COUNTED]"),
    (RUNNER, "_cannot(a) is False for a", "_cannot(a) is not True for a"),
    (RUNNER, "[_cannot(a) is True for a in others]", "[_cannot(a) is not False for a in others]"),
    (RUNNER, '{"tool_calls", "context"}', '{"tool_calls"}'),
    (RUNNER, '{"tool_calls", "context"}', '{"tool_calls", "context", "timeout"}'),
    (RUNNER, "n=10, method", "n=20, method"),
    (RUNNER, 'method="inclusive"', 'method="exclusive"'),
    (RUNNER, '{"median": median(values)', '{"median": fmean(values)'),
    (RUNNER, "[b - a for", "[a - b for"),
    (RUNNER, 'if {"A0", "A2"} <= set(names)', "if len(names) == 2"),
    (
        RUNNER,
        'sha([q.model_dump(mode="json") for q in opened.questions])',
        "sha([q.id for q in opened.questions])",
    ),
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
        test = [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-x",
            "-p",
            "no:cacheprovider",
            TESTS[name],
            *FOUND,
        ]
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
