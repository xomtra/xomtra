"""Seeded faults of the evaluation: does an independent test see each one?

    uv run python spike/evaluation/tests/mutate_harness.py

Works on a copy of ``spike/``. Ends with 1 when a fault survives or no longer applies, and
with 2 when the tests fail without a fault: then they would "see" every one.
"""

import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).parents[3]
HOME = "spike/evaluation/home.py"
CLIENT = "spike/evaluation/anthropic_api.py"
BUDGET, HARNESS = "spike/evaluation/budget.py", "spike/evaluation/harness.py"
RUNNER = "spike/evaluation/runner.py"
PILOT = "spike/evaluation/pilot.py"
BACKUPS = "spike/evaluation/backups.py"
SERVER = "spike/server/data.py"
TRIAL = "spike/evaluation/trial.py"
MEASURE = "spike/evaluation/measure.py"
EXAM = "spike/evaluation/exam.py"
QUESTIONS = "spike/evaluation/questions.py"
TESTS = {
    HOME: "spike/evaluation/tests/test_home_negative.py",
    CLIENT: "spike/evaluation/tests/test_anthropic_api_negative.py",
    BUDGET: "spike/evaluation/tests/test_budget_negative.py",
    HARNESS: "spike/evaluation/tests/test_harness_negative.py",
    RUNNER: "spike/evaluation/tests/test_runner_negative.py",
    PILOT: "spike/evaluation/tests/test_pilot_negative.py",
    BACKUPS: "spike/evaluation/tests/test_backups_negative.py",
    SERVER: "spike/evaluation/tests/test_backups_negative.py",
    MEASURE: "spike/evaluation/tests/test_measure.py",
    TRIAL: "spike/evaluation/tests/test_trial_negative.py",
    EXAM: "spike/evaluation/tests/test_exam.py",
    QUESTIONS: "spike/evaluation/tests/test_questions.py",
}
FOUND = [
    "spike/evaluation/tests/test_findings_362.py",
    "spike/evaluation/tests/test_findings_368.py",
    "spike/evaluation/tests/test_findings_370.py",
    "spike/evaluation/tests/test_runner.py",
    "spike/evaluation/tests/test_findings_374.py",
    "spike/evaluation/tests/test_findings_410.py",
    "spike/evaluation/tests/test_pilot.py",
    "spike/evaluation/tests/test_backups.py",
    "spike/evaluation/tests/test_findings_424.py",
    "spike/evaluation/tests/test_trial.py",
    "spike/evaluation/tests/test_findings_432.py",
]
CAUGHT = "except (Exception, asyncio.CancelledError) as error:"
LIMIT = "self.spent(phase) + more > self._limits[phase]"
TOTAL = " or self.spent() + more > self._total"
WHOLE = "whole = type(number) is int and type(amount) is int"
MARKED = "        _replace(self._mark, self._bytes)"
BOOKED = "        _append(file, line)\n"
KEPT = "        self._bytes += line\n"
LOST = 'if short or _mark(self._bytes[: mark["bytes"]]) != mark:'
START = 'self._bytes[: mark["bytes"]]'
NEW_PRICE = "self._entries[number][::2] == (phase, False)"
TABLES = "FROM duckdb_tables() \"\n        \"WHERE database_name = 'lake'"
FAULTS = [
    (HARNESS, 'if who.get("roles") != [role]:', 'if role not in who.get("roles", []):'),
    (HARNESS, 'if who.get("roles") != [role]:', "if False:"),
    (HARNESS, '            "role": role,\n', ""),
    (HARNESS, "    except (KeyError, TypeError) as err:", "    except KeyError as err:"),
    (HARNESS, "    except (KeyError, TypeError) as err:", "    except TypeError as err:"),
    (HARNESS, "> branch.grant.max_rows:", "> 10 * branch.grant.max_rows:"),
    (HARNESS, "> branch.grant.max_rows:", ">= branch.grant.max_rows:"),
    (
        RUNNER,
        "opened.place.views, opened.place.roles[name]",
        "opened.place.views",
    ),
    (HOME, 'config={"temp_directory": spill}', ""),
    (HOME, "lake(household(), folder)", "lake(household())"),
    (BACKUPS, 'config={"temp_directory": folder}', ""),
    (BACKUPS, "            path.unlink()\n", ""),
    (BACKUPS, "{BRANCH: ROLE}", '{BRANCH: "xomtra.Admin"}'),
    (PILOT, "    as_ctrl_c()\n", ""),
    (PILOT, "signal.getsignal(signal.SIGINT) is signal.SIG_IGN", "False"),
    (PILOT, "(signal.SIGTERM, signal.SIGHUP)", "(signal.SIGTERM,)"),
    (PILOT, "signal.getsignal(number) is signal.SIG_DFL", "True"),
    (SERVER, '            "views": sorted(query.views),\n', ""),
    (SERVER, "sorted(query.views)", "sorted(query.views)[:1]"),
    (SERVER, "sorted(query.views)", "sorted(access.allowed_views)"),
    (SERVER, "sorted(query.views)", "[view for view in access.allowed_views if view in sql]"),
    (SERVER, "if c.sensitivity is Sensitivity.NONE]", "if c.loaded]"),
    (
        SERVER,
        'AND dataset = ?) "\n                    f"FROM {stored.table(\'silver\')}"',
        'AND dataset = ?) "\n                    f"FROM {stored.table(\'bronze\')}, range(2)"',
    ),
    (BACKUPS, "    not_installed()\n", ""),
    (BACKUPS, "            lockdown(con, [])\n", ""),
    (BACKUPS, " (READ_ONLY)", ""),
    (QUESTIONS, "if apart and len(found) == 1", "if found"),
    (QUESTIONS, "if apart and len(found)", "if len(found)"),
    (QUESTIONS, "len(reply.ids) == 1", "reply.ids"),
    (HOME, "tempfile.TemporaryDirectory(p", "tempfile.TemporaryDirectory(delete=False, p"),
    (BACKUPS, "in tables[stored.dataset.name]\n", "in tables[stored.dataset.name][1:]\n"),
    (
        BACKUPS,
        'tables = made["commcell"]',
        'made["cmdb"]["items"][0]["os"] = str(made["truth"]["faults"][0]["kind"])\n'
        '    tables = made["commcell"]',
    ),
    (
        BACKUPS,
        'tables = made["commcell"]',
        'made["cmdb"]["items"][0]["os"] = made["cmdb"]["items"][0]["owner"]\n'
        '    tables = made["commcell"]',
    ),
    (BACKUPS, 'idp="dev"', 'idp="elsewhere"'),
    (BACKUPS, "{BRANCH: Policy", '{"A0": Policy.load(POLICY).roles[ROLE], BRANCH: Policy'),
    (BACKUPS, 'commvault", contracts.JOBS, "end_utc"', 'commvault", contracts.JOBS'),
    (HARNESS, '("datasets", "view")', '("datasets", "source")'),
    (BACKUPS, "roles=(ROLE,)", 'roles=("xomtra.Admin",)'),
    (BACKUPS, ".roles[ROLE]", '.roles["xomtra.Admin"]'),
    (BACKUPS, "rows, shape.end)", "rows, shape.night(0))"),
    (BACKUPS, "development(SHAPE)[source]", 'development(SHAPE)["E-CV"]'),
    (BACKUPS, "for d in DATASETS),", "for d in DATASETS[1:]),"),
    (BACKUPS, '"data": fingerprint(con)}', '"data": ""}'),
    (HARNESS, "        if len(listing) != 1:\n", "        if not listing:\n"),
    (HARNESS, "        if len(listing) != 1:\n", "        if len(listing) > 1:\n"),
    (HARNESS, "            if name in LISTINGS:\n", '            if name == "list_views":\n'),
    (HARNESS, "            if name in LISTINGS:\n", '            if name == "describe_source":\n'),
    (PILOT, 'if overlooked or git("status", "--porcelain", "--untracked-files=all"):', "if False:"),
    (PILOT, "if overlooked or git(", "if git("),
    (PILOT, "--untracked-files=all", "--untracked-files=no"),
    (PILOT, ', "--untracked-files=all"', ""),
    (PILOT, '"status", "--porcelain", "--untracked-files=all"', '"diff", "--name-only"'),
    (PILOT, "            cwd=ROOT,\n", ""),
    (PILOT, "            env=clean,\n", ""),
    (PILOT, 'if line[0] != "H"', "if line[0].islower()"),
    (PILOT, 'if line[0] != "H"', 'if line[0] == "S"'),
    (PILOT, "        if done.returncode:\n", "        if False:\n"),
    (PILOT, "path.expanduser().resolve()", "path.expanduser().absolute()"),
    (PILOT, "path.expanduser().resolve()", "path.resolve()"),
    (PILOT, "for folder in (found, *found.parents)", "for folder in found.parents"),
    (PILOT, "for folder in (found, *found.parents)", "for folder in (found, *found.parents[:1])"),
    (PILOT, '(folder / ".git").exists() or ', ""),
    (PILOT, '(folder / ".git").exists()', '(folder / ".git").is_dir()'),
    (PILOT, " or (folder.exists() and folder.samefile(ROOT))", ""),
    (PILOT, "folder.samefile(ROOT)", "folder == ROOT"),
    (PILOT, "ledger.parent == mark.parent", "False"),
    (PILOT, "outside(given.key), outside(given.record)", "given.key, outside(given.record)"),
    (PILOT, "outside(given.key), outside(given.record)", "outside(given.key), given.record"),
    (PILOT, "outside(given.ledger), outside(given.mark)", "given.ledger, outside(given.mark)"),
    (PILOT, "outside(given.ledger), outside(given.mark)", "outside(given.ledger), given.mark"),
    (PILOT, "Haiku(read_key(key))", "Haiku(key.read_text().strip())"),
    (PILOT, "if not given.pay:", "if False:"),
    (
        PILOT,
        "        if not given.pay:",
        "        os.close(os.open(record_file, os.O_CREAT))\n        if not given.pay:",
    ),
    (PILOT, "| os.O_EXCL", "| os.O_TRUNC"),
    (PILOT, "0o600)", "0o666)"),
    (PILOT, "            path.unlink()\n", "            pass\n"),
    (PILOT, "and not path.stat().st_size", "and path.name"),
    (PILOT, "                    line(dumps(", "                    str(dumps("),
    (PILOT, "given.price, keep)", "given.price)"),
    (PILOT, "        partial.unlink(missing_ok=True)\n", ""),
    (PILOT, "            if record is None:\n                raise\n", "            raise\n"),
    (PILOT, "whole(dumps(record))", 'whole(dumps(record | {"key": read_key(key)}))'),
    (PILOT, 'print("nothing was sent;', 'print(key.read_text(), "nothing was sent;'),
    (PILOT, 'return bool(record["valid"])', "return True"),
    (PILOT, "given.repetitions)", "1)"),
    (PILOT, "criteria.budget_usd, given.mark)\n    async", "criteria.budget_usd)\n    async"),
    (PILOT, "BudgetExceeded, OSError, ValueError)", "BudgetExceeded, ValueError)"),
    (PILOT, "BudgetExceeded, OSError, ValueError)", "OSError, ValueError)"),
    (PILOT, 'if any("sk-ant-" in word for word in words):', "if False:"),
    (PILOT, '"allow_abbrev": False', '"allow_abbrev": True'),
    (RUNNER, "            keep(answers[-1])\n", ""),
    (
        RUNNER,
        f"    {CAUGHT}\n        if record",
        "    except Exception as error:\n        if record",
    ),
    (RUNNER, f"    {CAUGHT}\n        problem", "    except Exception as error:\n        problem"),
    (RUNNER, "(ledger.own - before)", "(ledger.spent() - before)"),
    (RUNNER, "json.dumps(record, indent", "json.dumps(record, ensure_ascii=False, indent"),
    (BUDGET, "self.own += amount - booked", "self.own += amount"),
    (BUDGET, 'type(mark.get("bytes")) is not int', "False"),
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
    (HOME, "lake(household(), folder)", "lake(household(30), folder)"),
    (HOME, "con.execute(\"SET TimeZone = 'UTC'\")  # refused", "pass  # refused"),
    (CLIENT, "mode & 0o077", "mode & 0o044"),
    (CLIENT, "mode & 0o077", "mode & 0o066"),
    (CLIENT, "os.fstat(file.fileno())", "os.lstat(path)"),
    (
        CLIENT,
        '    if not KEY.fullmatch(key):\n        raise RunInvalid("the file does',
        '    if not KEY.match(key):\n        raise RunInvalid("the file does',
    ),
    (
        CLIENT,
        '        if not KEY.fullmatch(key):\n            raise RunInvalid("not a',
        '        if not KEY.search(key):\n            raise RunInvalid("not a',
    ),
    (
        CLIENT,
        '"the file does not hold a key of the Messages API"',
        'f"the file does not hold a key: {key}"',
    ),
    (CLIENT, "if HEADERS in os.environ:", "if os.environ.get(HEADERS):"),
    (CLIENT, "setLevel(logging.WARNING)", "setLevel(logging.DEBUG)"),
    (CLIENT, "trust_env=False", "trust_env=True"),
    (CLIENT, "follow_redirects=False", "follow_redirects=True"),
    (CLIENT, "base_url=ADDRESS", "base_url=None"),
    (CLIENT, "max_retries=0", "max_retries=1"),
    (CLIENT, "            api_key=key,\n", "            api_key=None,\n"),
    (
        CLIENT,
        "        self._client = anthropic",
        "        self.key = key\n        self._client = anthropic",
    ),
    (
        CLIENT,
        "self._client.messages.count_tokens(**_prompt(request))",
        "self._client.messages.count_tokens(**_prompt(request) | {'system': ''})",
    ),
    (CLIENT, "max_tokens=request.max_output", "max_tokens=request.max_output * 2"),
    (CLIENT, '            service_tier="standard_only",\n', ""),
    (CLIENT, '            inference_geo="global",  # another place has another price\n', ""),
    (CLIENT, "if not isinstance(message, anthropic.types.Message):", "if False:"),
    (CLIENT, 'answer.get("model") != MODEL', 'answer.get("model") == "claude-opus-5-6"'),
    (
        CLIENT,
        'answer.get("model") != MODEL',
        'not str(answer.get("model")).startswith("claude-haiku")',
    ),
    (CLIENT, 'answer.get("model") != MODEL', 'str(answer.get("model")).lower() != MODEL'),
    (CLIENT, '"model": MODEL,', '"model": os.environ.get("ANTHROPIC_MODEL", MODEL),'),
    (CLIENT, '{"type": "ephemeral"}', '{"type": "ephemeral", "ttl": "1h"}'),
    (
        CLIENT,
        '(None, "standard"),\n        "another speed"',
        '(None, "standard", "batch"),\n        "another speed"',
    ),
    (CLIENT, '(None, "global", "not_available")', '(None, "global", "not_available", "eu")'),
    (
        CLIENT,
        "any(tools.values()))",
        'tools.get("web_search_requests"))',
    ),
    (CLIENT, "not isinstance(tools, dict) or", ""),
    (CLIENT, "not isinstance(parts, dict)", "False"),
    (CLIENT, "if count != 0} != minutes", "if count != 0} == {'ephemeral_1h_input_tokens': 50}"),
    (CLIENT, "sk-ant-api[0-9]{2}-", "sk-ant-(?!admin)"),
    (CLIENT, 'usage.get("cache_read_input_tokens")', 'usage.get("cache_read_input_tokens", 0)'),
    (CLIENT, 'getattr(counted, "input_tokens", None)', "counted.input_tokens"),
    (CLIENT, ", TypeError, RecursionError) as err", ", TypeError) as err"),
    (CLIENT, "if any(type(count) is not int for count in counts.values()):", "if False:"),
    (
        CLIENT,
        'error = ConnectionError("no connection to the API")',
        'error = RunInvalid("no connection to the API")',
    ),
    (CLIENT, "_word(err.request_id)", "err.request_id"),
    (CLIENT, "_word(err.type)", "err.type"),
    (CLIENT, "{408, 429}", "{408}"),
    (CLIENT, "SERVER_ERROR = {408, 429}, 500", "SERVER_ERROR = {408, 429}, 501"),
    (CLIENT, "SERVER_ERROR = {408, 429}, 500", "SERVER_ERROR = {408, 429}, 400"),
    (CLIENT, "\\w{1,64}", ".{1,64}"),
    (CLIENT, ", ValueError, TypeError, Rec", ", TypeError, Rec"),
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
    (BUDGET, 'self._path.open("r+b"', 'self._path.open("a+b"'),
    (BUDGET, 'path.open("xb"', 'path.open("wb"'),
    (BUDGET, "            if self._passed(phase):\n", "            if False:\n"),
    (BUDGET, "min(counts) >= 0 and", ""),
    (BUDGET, "self.prompt > 0 and", ""),
    (BUDGET, "and self.output > 0", ""),
    (BUDGET, "usage.prompt > LONG_PROMPT", "False"),
    (BUDGET, "self.input + self.cache_read + self.cache_write", "self.input"),
    (BUDGET, "(100, 500, 10, 125)", "(100, 500, 10, 0)"),
    (BUDGET, "if not _follows(self._entries, known):", "if False:"),
    (BUDGET, "                self._entries = known  # the next", "                # the next"),
    (BUDGET, "            self._check_mark()\n", ""),
    (
        BUDGET,
        "            self._check_mark()\n",
        "            self._entries or self._check_mark()\n",
    ),
    (BUDGET, LOST, f'if short or len({START}) != mark["bytes"]:'),
    (BUDGET, LOST, f'if short or _mark({START})["sha256"] != mark["sha256"]:'),
    (BUDGET, LOST, "if short:"),
    (BUDGET, LOST, LOST.replace("short or ", "")),
    (BUDGET, LOST, LOST.replace('[: mark["bytes"]]', "")),
    (BUDGET, 'if not self._bytes.endswith(b"\\n"):', "if False:"),
    (
        BUDGET,
        "        mark = json.loads(self",
        "        if not self._mark.exists():\n            return\n        mark = json.loads(self",
    ),
    (BUDGET, MARKED, "        pass"),
    (BUDGET, BOOKED + KEPT + MARKED, KEPT + MARKED + "\n" + BOOKED),
    (BUDGET, MARKED, "        if not self._entries[number][2]:\n    " + MARKED),
    (BUDGET, KEPT, ""),
    (BUDGET, MARKED, MARKED.replace("_bytes", "_path.read_bytes()")),
    (BUDGET, "self._mark = mark or path", "self._mark = path"),
    (BUDGET, "return cls(path, budget, mark)", "return cls(path, budget)"),
    (BUDGET, "        if mark.exists():\n", "        if False:\n"),
    (BUDGET, "        _replace(mark, _line(HEADER))\n", '        _replace(mark, b"")\n'),
    (BUDGET, 'new = path.with_name(f"{path.name}.new")', "new = path"),
    (
        BUDGET,
        "        _append(file, _line(_mark(ledger)))\n",
        "        file.write(_line(_mark(ledger)))\n",
    ),
    (BUDGET, "    new.replace(path)", "    path.write_bytes(new.read_bytes())"),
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
    (HARNESS, "read = _names(name, result)", "pass"),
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
    (RUNNER, "test=setup.trial is not None", "test=True"),
    (RUNNER, "if {q.source for q in known.questions} != {setup.source}:", "if False:"),
    (RUNNER, 'start["instance"].get("data") != known.data:', "False:"),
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
    (RUNNER, "PILOT.get(setup.source, set())", "{*PILOT['E-HA'], 'A0'}"),
    (RUNNER, "if model.name != criteria.model.id:", "if False:"),
    (RUNNER, "if setup.repetitions < 1:", "if setup.repetitions < 0:"),
    (RUNNER, "    if wrong:\n", "    if len(wrong) > 1:\n"),
    (RUNNER, "> ledger.left(setup.phase)", "> ledger._limits[setup.phase]"),
    (RUNNER, "planned * price_usd", "len(known.questions) * price_usd"),
    (RUNNER, "async with branch.client.new() as client:", "async with branch.client as client:"),
    (RUNNER, "branch.grant, opened.place.views, ", "branch.grant, branch.grant.views, "),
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
        f"{CAUGHT}\n        problem",
        "except (BudgetExceeded, RunInvalid) as error:\n        problem",
    ),
    (
        RUNNER,
        "        else:\n            results = summary(",
        "        if answers:\n            results = summary(",
    ),
    (RUNNER, '"valid": problem is None', '"valid": True'),
    (RUNNER, "(ledger.own - before)", "ledger.own"),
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
    (TRIAL, 'if criteria.state != "frozen":', "if False:"),
    (TRIAL, "if fingerprints(found, trial.salt) != trial.published.get(source):", "if False:"),
    (TRIAL, "!= sum(exam.INDEPENDENT.values())", "> sum(exam.INDEPENDENT.values())"),
    (TRIAL, "other.questions(source, make(shape), shape)", "other.questions(source, made, shape)"),
    (TRIAL, "{type(err).__name__}", "{err}"),
    (TRIAL, "if not all(n[", "if not any(n["),
    (TRIAL, 'n["as_planned"] and not n["not_whole"]', 'n["as_planned"]'),
    (TRIAL, "if any(rehearsal.differing(con, made).values()):", "if False:"),
    (TRIAL, 'problem and str(problem).partition(":")[0]', "problem"),
    (TRIAL, '"repetitions", "planned",', '"repetitions", "planned", "set",'),
    (TRIAL, "hmac.new(trial.salt,", 'hmac.new(b"",'),
    (TRIAL, "seed: int = field(repr=False)", "seed: int"),
    (TRIAL, "salt: bytes = field(repr=False)", "salt: bytes"),
    (BUDGET, "(budget.test_runs - budget.reserved_for_later)", "budget.test_runs"),
    (BUDGET, "return min(self._limits[phase] - self.spent(phase),", "return max(0,"),
    (RUNNER, "test=setup.trial is not None", "test=False"),
    (RUNNER, "if setup.repetitions != criteria.repetitions.chosen:", "if False:"),
    (RUNNER, 'return "test_runs" if self.trial else "pilot"', 'return "pilot"'),
    (RUNNER, "phase=setup.phase", 'phase="pilot"'),
    (RUNNER, "MUCH_LOWER = 0.20", "MUCH_LOWER = 0.30"),
    (
        RUNNER,
        '(("author", "test-a"), ("independent", "test-b"))',
        '(("author", "test-a"), ("independent", "test-a"))',
    ),
    (RUNNER, 'if int(a.question.split("-")[-2]) in COUNTED]', "]"),
    (RUNNER, 'low95=found["low"]', 'low95=found["estimate"]'),
    (MEASURE, 'os.environ.pop(name, "")', 'os.environ.get(name, "")'),
    (MEASURE, 'text = text.replace(word, "[secret]")', "pass"),
    (MEASURE, "if not given.pay:", "if False:"),
    (MEASURE, "print(json.dumps(shown, indent=2))", "print(shown, secret)"),
    (MEASURE, "            os.dup2(log.fileno(), number)\n", ""),
    (MEASURE, "redirect_stdout(log), redirect_stderr(log)", "nullcontext()"),
    (MEASURE, "        with silenced(given.folder):\n", "        if True:\n"),
    (MEASURE, "return trial.public(record)", "return record"),
    (MEASURE, "{type(error).__name__}", "{error}"),
    (MEASURE, 'raise RunInvalid("the seed is chosen after the freeze")', "pass"),
    (MEASURE, "secrets.randbits(63)", "secrets.randbits(16)"),
    (MEASURE, "    if given.price is not None or", "    if"),
    (MEASURE, '            raise RunInvalid("a pilot needs --price")', "            return 0.001"),
    (
        MEASURE,
        "criteria.repetitions.chosen,\n        trial=drawn(secret),",
        "criteria.repetitions.chosen,",
    ),
    (MEASURE, "sorted(branches | PILOT.get(given.source, set()))", "sorted(branches)"),
    (MEASURE, "                line(clean(", "                str(clean("),
    (MEASURE, "            whole(clean(dumps(record)))", "            whole(dumps(record, None))"),
    (RUNNER, "if setup.seconds != ANSWER_SECONDS:", "if False:"),
    (RUNNER, "if setup.seed == setup.trial.seed:", "if False:"),
    (RUNNER, "trial.quiet() if setup.trial else nullcontext()", "nullcontext()"),
    (RUNNER, "the run did not open: {type(error).__name__}", "the run did not open: {error}"),
    (RUNNER, 'problem, results = f"{type(error).__name__}: {error}", {}', 'problem = f"{error}"'),
    (TRIAL, "if trial.seed == SHAPE.seed:", "if False:"),
    (TRIAL, "    logging.disable(logging.CRITICAL)\n", ""),
    (EXAM, "-{q.type}-[1-9]", "-.*[1-9]"),
    (EXAM, "for text, n in texts.items() if n > 1]", "for text, n in texts.items() if n > 2]"),
    (TRIAL, "    not_installed()\n", ""),
    (TRIAL, "troubles=troubles)", "troubles={})"),
    (TRIAL, "shape, plan.count, folder", "shape, 3, folder"),
    (TRIAL, 'and not n["not_whole"] for n in done)', 'and not n["not_whole"] for n in done[-1:])'),
    (
        TRIAL,
        "if any(rehearsal.differing(con, made).values()):",
        "if all(rehearsal.differing(con, made).values()):",
    ),
    (
        TRIAL,
        "if fingerprints(found, trial.salt) != trial.published.get(source):",
        'if fingerprints(found, trial.salt)["set"] != trial.published.get(source, {}).get("set"):',
    ),
    (
        TRIAL,
        "if fingerprints(found, trial.salt) != trial.published.get(source):",
        'if fingerprints(found, trial.salt)["answers"] != trial.published.get('
        'source, {}).get("answers"):',
    ),
    (
        TRIAL,
        "**{name: record[name] for name in PUBLIC},",
        '**{n: v for n, v in record.items() if n != "answers"},',
    ),
    (TRIAL, '"answered": len(record["answers"]),', '"answered": record["answers"],'),
    (TRIAL, 'canonical(["seed", trial.seed])', 'canonical(["seed", 0])'),
    (
        TRIAL,
        'hmac.new(trial.salt, canonical(["seed", trial.seed]), hashlib.sha256)',
        'hashlib.sha256(canonical(["seed", trial.seed]))',
    ),
    (
        RUNNER,
        'round(parts["author"] - parts["independent"], 9) >=',
        '(parts["author"] - parts["independent"]) >=',
    ),
    (RUNNER, 'parts["independent"], 9) >= MUCH', 'parts["independent"], 9) > MUCH'),
    (RUNNER, "[criteria.interval.method]", '["cluster_bootstrap"]'),
    (RUNNER, "name = f\"{source.lower().replace('-', '_')}_accuracy", 'name = f"e_cv_accuracy'),
    (RUNNER, "partial(trial.place, self.trial, criteria)", "SOURCES[self.source].place"),
]


def tested(name: str, text: str, tests: Sequence[str]) -> int:
    """How pytest ends in a copy where the file ``name`` has this text."""
    with tempfile.TemporaryDirectory() as folder:
        ignore = shutil.ignore_patterns("__pycache__")
        shutil.copytree(ROOT / "spike", Path(folder, "spike"), ignore=ignore)
        shutil.copytree(ROOT / "docs/evaluation", Path(folder, "docs/evaluation"))
        shutil.copytree(ROOT / ".github/workflows", Path(folder, ".github/workflows"))
        Path(folder, name).write_text(text, encoding="utf-8")
        Path(folder, "pytest.ini").write_text("[pytest]\nasyncio_mode = auto\npythonpath = .\n")
        test = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *tests]
        done = subprocess.run(test, cwd=folder, capture_output=True, text=True, check=False)  # noqa: S603
    return done.returncode


def survives(fault: tuple[str, str, str]) -> str | None:
    name, old, new = fault
    source = (ROOT / name).read_text("utf-8")
    if source.count(old) != 1:
        return f"does not apply: {old!r}"
    code = tested(name, source.replace(old, new), [TESTS[name], *FOUND])
    # 1: a test failed. Anything else (0 passed, 2 to 5 broken) says nothing about the fault.
    return None if code == 1 else f"exit {code}: {old!r} -> {new!r}"


def main() -> int:
    # A shell that starts this in the background has it ignore Ctrl+C, and so do the tests.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    tests = [*dict.fromkeys([*TESTS.values(), *FOUND])]
    if code := tested(HOME, (ROOT / HOME).read_text("utf-8"), tests):
        print(f"the tests fail without a fault (exit {code})")
        return 2
    with ThreadPoolExecutor(4) as pool:
        left = [text for text in pool.map(survives, FAULTS) if text]
    print(f"{len(FAULTS) - len(left)} of {len(FAULTS)} faults seen", *left, sep="\n")
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())
