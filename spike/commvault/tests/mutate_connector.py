"""Seeded faults of the connector, the contract and the signed list: does a test see each?

    uv run python spike/commvault/tests/mutate_connector.py

Works on a copy of ``spike/``. Ends with 1 when a fault survives or no longer applies.
"""

import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).parents[3]
Fault = tuple[str, str, str]  # the file, its text and what stands there instead
CLIENT, CONTRACT = "spike/commvault/client.py", "spike/common/contract.py"
SIGNED = "spike/common/signed.py"
TESTS = [
    "spike/common/tests/test_contract_negative.py",
    "spike/common/tests/test_signed_negative.py",
    "spike/commvault/tests/test_client_negative.py",
    "spike/commvault/tests/test_client_pages_negative.py",
]
FAULTS = [
    (CLIENT, 'if url.scheme != "https":', "if False:"),
    (
        CLIENT,
        "ssl.create_default_context(cafile=ca_file)",
        "ssl._create_unverified_context(cafile=ca_file)",
    ),
    (
        CLIENT,
        "ssl.create_default_context(cafile=ca_file)",
        "(lambda c: (c.load_default_certs(), c)[1])(ssl.create_default_context(cafile=ca_file))",
    ),
    (CLIENT, '"GET", target', '"POST", target'),
    (CLIENT, '"GET", target, headers', '"GET", target, "x", headers'),
    (CLIENT, '"orderby": key,', ""),
    (CLIENT, '"orderby": key,', '"orderby": key, "token": self._token,'),
    (CLIENT, '"Accept": "application/json"}', '"Cookie": self._token}'),
    (CLIENT, "if answer.status != OK:", "if answer.status >= 400:"),
    (
        CLIENT,
        'raise SourceError(f"the server answered with status {answer.status}")',
        'raise SourceError(f"the server answered with status {answer.status} {answer.reason}")',
    ),
    (
        CLIENT,
        'raise TemporaryError(f"the server answered with status {answer.status}")',
        'raise TemporaryError(f"status {answer.status} {answer.headers}")',
    ),
    (CLIENT, "if len(data) > self._limits.page_bytes:", "if False:"),
    (CLIENT, "len(data) > self._limits.page_bytes", "len(data) >= self._limits.page_bytes"),
    (CLIENT, "            watch.start()\n", ""),
    (CLIENT, "socket.socket.shutdown(connected, socket.SHUT_RDWR)", "connected.shutdown(2)"),
    (CLIENT, "http.client.HTTPSConnection(", "http.client.HTTPConnection("),
    (CLIENT, "timeout=self._limits.seconds, context=self._tls", "timeout=self._limits.seconds"),
    (CLIENT, "if time.monotonic() > end:", "if False:"),
    (CLIENT, "if size > limits.pull_bytes:", "if False:"),
    (CLIENT, "({type(err).__name__})", "({err})"),
    (CLIENT, "if answer.length:", "if False:"),
    (CLIENT, "except (OSError, http.client.HTTPException) as err", "except OSError as err"),
    (CLIENT, "parse_constant=no_number", "parse_constant=None"),
    (CLIENT, "suppress(ValueError, RecursionError)", "suppress(ValueError)"),
    (CLIENT, "GUID.fullmatch(value)", "GUID.match(value)"),
    (CLIENT, "guid(dataset, report), sets[0])", "dataset, sets[0])"),
    (CLIENT, "guid(found[0], report)", "found[0]"),
    (CLIENT, 'or page.get("failures")', ""),
    (CLIENT, "type(count) is not int", "not isinstance(count, int)"),
    (CLIENT, "if not isinstance(listed, list):", "if listed is None:"),
    (CLIENT, 'answer.get("reports") if isinstance(answer, dict) else None', "answer"),
    (CLIENT, "if len(records) > asked:", "if len(records) > limits.page_rows:"),
    (CLIENT, "if len(records) < asked:", "if not records and asked:"),
    (CLIENT, "offset -= overlap", "offset -= 1"),
    (CLIENT, "offset -= overlap", "pass"),
    (CLIENT, "if count < counted - overlap:", "if False:"),
    (CLIENT, "if count < counted - overlap:", "if count < counted:"),
    (CLIENT, "            counted = count\n", ""),
    (CLIENT, "min(OVERLAP, limits.page_rows // 2)", "limits.page_rows // 2"),
    (CLIENT, "OVERLAP = 100 ", "OVERLAP = 99 "),
    (CLIENT, "OVERLAP = 100 ", "OVERLAP = 101 "),
    (CLIENT, "if offset >= count:", "if len(records) < limits.page_rows:"),
    (CLIENT, "pairwise(keys)", "pairwise(keys[1:])"),
    (CLIENT, "dataset.clean(r) for r in records]", "dataset.clean(r) for r in records[-2:]]"),
    (CLIENT, 'answer.get("reports") if', 'answer.get("reports", answer.get("userHistory")) if'),
    (CLIENT, "one >= other", "one == other"),
    (CLIENT, "one >= other", "one > other"),
    (CLIENT, "keys[0] > last or", ""),
    (CLIENT, "keys[0] > last or", "True or"),
    (CLIENT, "if self.page_rows < 2:", "if self.page_rows < 1:"),
    (CLIENT, "or keys[-1] <= last", ""),
    (CLIENT, "for row in cleaned:  #", "for row in cleaned[1:]:  #"),
    (CLIENT, "rows.setdefault(row[key], row)", "rows[row[key]] = row"),
    (CLIENT, "for one in sorted(rows)]", "for one in rows]"),
    (CLIENT, "return keys[-1] if keys else None", "return last"),
    (CLIENT, "            if len(rows) > limits.rows:", "            if False:"),
    (CLIENT, "if c.type is Type.INTEGER", ""),
    (CLIENT, "if not sendable(url.hostname, url.path):", "if False:"),
    (
        CLIENT,
        "            connection.request(",
        "            token = self._token\n            connection.request(",
    ),
    (CONTRACT, "not isinstance(self.sensitivity, Sensitivity)", "False"),
    (CONTRACT, "not self.purpose.strip()", "not self.purpose"),
    (CONTRACT, '"untrusted_text", self.type is Type.TEXT', '"untrusted_text", False'),
    (CONTRACT, " and is_unicode(value)", ""),
    (CLIENT, "dataset.check_columns(names)", ""),
    (CLIENT, '"offset": offset,', '"offset": 0,'),
    (CLIENT, "*(name for r in records if isinstance(r, dict) for name in r)", ""),
    (CONTRACT, "NAME.fullmatch(self.name)", "NAME.match(self.name)"),
    (CONTRACT, "isinstance(n, str) and NAME.fullmatch(n)", "isinstance(n, str)"),
    (CONTRACT, "if not column.loaded:", "if False:"),
    (CONTRACT, "if c.loaded and c.name not in there", "if c.name not in there"),
    (CONTRACT, "not {column.type} or too large", "{value!r} is not {column.type}"),
    (CONTRACT, "a column has an invalid name", "{self.name} is an invalid name"),
    (CONTRACT, "if column.required:", "if False:"),
    (CONTRACT, "if not fits(value, column.type):", "if False:"),
    (CONTRACT, "return isinstance(value, bool)", "return isinstance(value, int)"),
    (CONTRACT, "return type(value) is int and value in INT64", "return isinstance(value, int)"),
    (CONTRACT, "return isinstance(value, str) and len(value)", "return len(str(value))"),
    (CONTRACT, 'raise ContractError(f"{self.name}: a record is not an object")', "return {}"),
    (CLIENT, "if report not in self._approved:", "if False:"),
    (CLIENT, "if not isinstance(approved, Approved):", "if False:"),
    (CLIENT, "if not self._approved.allows(report, sql):", "if False:"),
    (CLIENT, "if self._approved_source(dataset.report) != source:", "if False:"),
    (
        CLIENT,
        "if self._approved_source(dataset.report) != source:",
        "if not self._approved_source(dataset.report):",
    ),
    (
        CLIENT,
        "if self._approved_source(dataset.report) != source:",
        "if count and self._approved_source(dataset.report) != source:",
    ),
    (CLIENT, "if len(datasets) != 1:", "if not datasets:"),
    (CLIENT, "if len(found) != 1:", "if not found:"),
    (CLIENT, 'for page in definition["pages"]', 'for page in definition["pages"][:1]'),
    (CLIENT, 'r.get("reportName") == report', 'str(r.get("reportName")).strip().lower() == report'),
    (CLIENT, "its SQL is not the approved one", "its SQL is {sql}"),
    (SIGNED, "if len(content) > LIST_LIMIT:", "if False:"),
    (SIGNED, "len(content) > LIST_LIMIT", "len(content) >= LIST_LIMIT"),
    (SIGNED, "verify(content, signature,", 'verify(content.rstrip(b"\\n") + b"\\n", signature,'),
    (SIGNED, "except (SignatureError, UnicodeDecodeError)", "except SignatureError"),
    (SIGNED, "COMMENT.fullmatch(", "COMMENT.match("),
    (SIGNED, "COMMENT.fullmatch(", "COMMENT.search("),
    (SIGNED, "([1-9][0-9]{0,8})", "([0-9]+)"),
    (SIGNED, '([1-9][0-9]{0,8})", re.ASCII)', '([1-9]\\d*)")'),
    (SIGNED, "if int(comment[1]) < oldest:", "if False:"),
    (SIGNED, "if int(comment[1]) < oldest:", "if int(comment[1]) <= oldest:"),
    (SIGNED, "if int(comment[1]) < oldest:", "if comment[1] < str(oldest):"),
    (SIGNED, '.split("\\n")', ".splitlines()"),
    (SIGNED, "if not line and number == len(lines):", "if not line:"),
    (SIGNED, "if not line and number == len(lines):", "if not line.strip():"),
    (SIGNED, "LINE.fullmatch(line)", "LINE.match(line)"),
    (SIGNED, "LINE.fullmatch(line)", "LINE.fullmatch(line.strip())"),
    (SIGNED, "or match[2] in found", ""),
    (SIGNED, "or match[2] in found", "or found.get(match[2], match[1]) != match[1]"),
    (SIGNED, "[0-9a-f]{64})  (", "[0-9a-f]{64})\\s+("),
    (SIGNED, "{0,198}", "*"),
    (
        SIGNED,
        "self._reports.get(report) == fingerprint(sql)",
        "fingerprint(sql) in self._reports.values()",
    ),
    (SIGNED, "isinstance(sql, str) and", ""),
    (SIGNED, "sql.encode(errors", '"\\n".join(sql.splitlines()).encode(errors'),
    (SIGNED, "sql.encode(errors", 'sql.replace("\\r\\n", "\\n").encode(errors'),
    (SIGNED, "sql.encode(errors", "sql.strip().encode(errors"),
    (CLIENT, "return Source(own, ", 'return Source("", '),
    (CLIENT, "report), sets[0])", "report), {})"),
    (CLIENT, "report), sets[0])", 'report), sets[0]["GetOperation"])'),
    (CLIENT, '(definition["guid"], ', "(own, "),
    (CLIENT, 'definition["guid"], ', 'definition.get("guid", own), '),
    (CLIENT, 'definition["report"]["customReportName"])', "report)"),
    (CLIENT, '["report"]["customReportName"])', '["report"].get("customReportName", report))'),
    (CLIENT, "if ids[0] != dataset:", "if False:"),
    (
        CLIENT,
        'ids = [d["guid"] for d in sets]',
        'ids = [d.get("guid", datasets[0][0]) for d in sets]',
    ),
    (CLIENT, "except (KeyError, TypeError)", "except KeyError"),
    (CLIENT, "except (KeyError, TypeError)", "except TypeError"),
    (SIGNED, "([!-~](?:[ -~]{0,198}[!-~])?)", "([!-~][ -~]{0,199})"),
    (SIGNED, "([!-~](?:[ -~]{0,198}[!-~])?)", "(\\S(?:[^\\x00-\\x1f]{0,198}\\S)?)"),
]


def run(fault: Fault | None, tests: list[str]) -> str:
    """'' when the tests saw the fault (or passed without one), else what went wrong."""
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder)
        for part in ("spike", "docs/evaluation", ".github/workflows"):
            shutil.copytree(ROOT / part, copy / part)
        shutil.copy(ROOT / "pyproject.toml", copy)
        if fault:
            name, old, new = fault
            text = (copy / name).read_text()
            if old not in text:
                return "does not apply"
            (copy / name).write_text(text.replace(old, new, 1))
        # A folder of its own: runs at once change the rights of the one they would share.
        own = f"--basetemp={copy / 'tmp'}"
        command = [sys.executable, "-m", "pytest", "-x", "-q", own, "-o", "pythonpath=.", *tests]
        result = subprocess.run(command, cwd=copy, capture_output=True, text=True, check=False)  # noqa: S603
        if fault is None:
            return "" if result.returncode == 0 else result.stdout
        if "error" in result.stdout.splitlines()[-1]:
            return "breaks the tests"
        return "" if result.returncode == 1 else "survives"


def main(faults: list[Fault], tests: list[str]) -> int:
    if broken := run(None, tests):
        print(broken)
        return 1
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda fault: run(fault, tests), faults))
    for (name, old, new), result in zip(faults, results, strict=True):
        if result:
            print(f"{result}: {name}: {old!r} -> {new!r}")
    print(f"{results.count('')} of {len(faults)} faults seen")
    return 0 if not any(results) else 1


if __name__ == "__main__":
    raise SystemExit(main(FAULTS, TESTS))
