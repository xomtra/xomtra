"""Seeded faults of the rehearsal, its test server and its workflow: each must be seen.

uv run python -m spike.tests.mutate_rehearsal  # about 15 minutes, needs PostgreSQL
"""

from spike.commvault.tests.mutate_connector import Fault, main

TESTS = [
    "spike/tests/test_rehearsal_negative.py",
    "spike/tests/test_rehearsal_complete.py",
    "spike/tests/test_rehearsal.py",
    "spike/tests/test_rehearsal_nights.py",
    "spike/tests/test_rehearsal_parts.py",
    "spike/rdbms/tests/test_address_negative.py",
]
REHEARSAL, SERVER = "spike/rehearsal.py", "spike/rdbms/tests/postgres.py"
LINKS = "spike/modules/links.py"
API, SYNTH = "spike/synth/api.py", "spike/synth/__init__.py"
CLIENT, FLOW = "spike/rdbms/client.py", ".github/workflows/spike.yml"
FAULTS: list[Fault] = [
    (FLOW, "  pull_request:\n", "  pull_request_target:\n"),
    (FLOW, "  push:\n", "  workflow_dispatch:\n  push:\n"),
    (FLOW, "permissions: {}", "permissions: write-all"),
    (FLOW, "      contents: read", "      contents: write"),
    (FLOW, "      contents: read", "      contents: read\n      id-token: write"),
    (FLOW, "persist-credentials: false", "persist-credentials: true"),
    (FLOW, "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9", "a/b@v7"),
    (FLOW, "path: rehearsal.json", "path: ."),
    (FLOW, "if-no-files-found: error", "if-no-files-found: ignore"),
    (FLOW, '"$GITHUB_STEP_SUMMARY"', '"$GITHUB_STEP_SUMMARY" || true'),
    (FLOW, "timeout-minutes: 15", "continue-on-error: true\n    timeout-minutes: 15"),
    (SERVER, "touch(mode=0o600)", "touch(mode=0o644)"),
    (SERVER, "secrets.token_hex(16)", '"synthetic-password"'),
    (SERVER, '"--no-sync")', '"--no-sync", "--set", f"cluster_name={PASSWORD}")'),
    (SERVER, "and p != top", ""),
    (CLIENT, 'SQL("abbrev({})" if kind == "inet" else "{}::text")', 'SQL("{}::text")'),
    (CLIENT, '"abbrev({})"', '"host({})"'),
    (CLIENT, '"abbrev({})"', '"public.abbrev({})"'),
    (CLIENT, 'if kind == "inet"', 'if kind in ("inet", "text")'),
    (REHEARSAL, "if self.total else None", "if self.total else exact_share(1, 1)"),
    (
        REHEARSAL,
        '"passed": criteria.passes(threshold, estimate=estimate, low95=low)',
        '"passed": True',
    ),
    (REHEARSAL, "Share(len(mine & truth), len(mine))", "Share(len(mine), len(mine))"),
    (REHEARSAL, "Share(len(mine & truth), len(truth))", "Share(len(truth), len(truth))"),
    (REHEARSAL, 'all(n["as_planned"] for n in done)', 'done[-1]["as_planned"]'),
    (REHEARSAL, "return found == planted", "return True"),
    (REHEARSAL, "states == planted", "states.keys() <= planted.keys()"),
    (REHEARSAL, "all(told.values())", "any(told.values())"),
    (REHEARSAL, "all(checks.values()) and", ""),
    (REHEARSAL, 'and all(j["passed"] for j in judged.values())', ""),
    (
        REHEARSAL,
        "for day in there_all.keys() | here_all.keys()",
        "for day in there_all.keys() & here_all.keys()",
    ),
    (REHEARSAL, "jobs_there == jobs_here", "True"),
    (REHEARSAL, "abs(there - here) <= VOLUME * there", "True"),
    (
        REHEARSAL,
        '    con.execute(f"CREATE TEMP VIEW jobs',
        '    return True\n    con.execute(f"CREATE TEMP VIEW jobs',
    ),
    (REHEARSAL, 'return 0 if report["ok"] else 1', "return 0"),
    (REHEARSAL, 'open("a", encoding', 'open("w", encoding'),
    (REHEARSAL, '"nights": done,', '"nights": done, "password": PASSWORD,'),
    (
        REHEARSAL,
        '"nights": done,',
        '"nights": done, "clients": made["commcell"]["clients"][:1],',
    ),
    (REHEARSAL, "found[tool] = {}\n", 'found[tool] = {"applications": []}\n'),
    # Of the author of the rehearsal: the checks that came after the findings.
    (REHEARSAL, "not any(wrong.values())", "True"),
    (REHEARSAL, 'not any(n["not_whole"] for n in done)', "True"),
    # The nights in which something goes wrong.
    (REHEARSAL, "report.failed.keys() == out", "report.failed.keys() <= out"),
    (REHEARSAL, "report.failed.keys() == out", "report.failed.keys() >= out"),
    (REHEARSAL, "report.written[name] == expected(seen[name], now)", "True"),
    (REHEARSAL, "whole = name in out and by_key", "whole = by_key"),
    (REHEARSAL, "name in out and by_key(stored, rows(con, stored)) == seen[name]", "name in out"),
    (REHEARSAL, 'if "late_job" in due', 'if "never" in due'),
    (REHEARSAL, 'if "changed_job" in due', 'if "never" in due'),
    (REHEARSAL, 'if "renamed_client" in due', 'if "never" in due'),
    (REHEARSAL, 'slow, trouble == "short_page"', "slow, False"),
    (
        REHEARSAL,
        "if unknown := set(troubles.values()) - set(get_args(Kind))",
        "if unknown := set()",
    ),
    (REHEARSAL, 'all(s["passed"] for s in ingested.values())', "True"),
    (REHEARSAL, 's["passed"] for s in independent.values()', "True for s in independent.values()"),
    (REHEARSAL, "min(kinds.values()) >= criteria.cases_per_kind", "sum(kinds.values()) > 0"),
    (REHEARSAL, 'or row.get("ci_id") in items].append', "and False].append"),
    (REHEARSAL, "    checks |= fresh(told, made, shape.end)\n", ""),
    (REHEARSAL, "datetime.fromisoformat(t) == end", "True"),
    (REHEARSAL, "len(found) == len(set(found))", "True"),
    (REHEARSAL, 'differences.get("counts") == kinds', "True"),
    (REHEARSAL, "args.out.unlink(missing_ok=True)", "pass"),
    (REHEARSAL, "except duckdb.CatalogException", "except ZeroDivisionError"),
    (REHEARSAL, "whole = (count, troubles or {}) ==", "whole = True or"),
    (
        REHEARSAL,
        "whole = (count, troubles or {}) == (plan.count,",
        "whole = (count, {}) == (count,",
    ),
    (REHEARSAL, "now.get(key) != row", "now[key] != row"),
    (REHEARSAL, "if importlib.util.find_spec(INDEPENDENT) is None", "if False"),
    # The fake with a page that is short, and what the errors of another session may change.
    (API, "rows = rows[:-1]", "pass"),
    (API, "envelope(offset, limit, total, columns", "envelope(offset, limit, len(rows), columns"),
    (SYNTH, '[c["client_id"] for c in commcell["clients"]] != before or ', ""),
    (SYNTH, ' or commcell["jobs"] != jobs', ""),
    (SYNTH, "jobs = [dict(j) for j in", "jobs = [j for j in"),
    (SYNTH, "if len(set(items)) != len(items)", "if False"),
    (SYNTH, 'faults | {"independent": cases}', "faults"),
    (SERVER, 'hostaddr=""', "connect_timeout=9"),
    (LINKS, "THEN split_part(clean(t), '/', 1) ELSE", "THEN clean(t) ELSE"),
]

if __name__ == "__main__":
    raise SystemExit(main(FAULTS, TESTS))
