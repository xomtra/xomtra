"""Seeded faults of the views and tools of the server: does a test see each?

    uv run python -m spike.server.tests.mutate_server

Ends with 1 when a fault survives or no longer applies.
"""

from spike.commvault.tests.mutate_connector import main

DATA, SERVER, POLICY = "spike/server/data.py", "spike/server/server.py", "spike/server/policy.yaml"
TESTS = [
    "spike/server/tests/test_server_negative.py",
    "spike/server/tests/test_server.py",
    "spike/server/tests/test_guidelines.py",
]
FAULTS = [
    (DATA, "if c.sensitivity is Sensitivity.NONE", "if c.sensitivity is not Sensitivity.PII"),
    (
        DATA,
        "if c.sensitivity is Sensitivity.NONE",
        "if c.sensitivity is not Sensitivity.UNCLASSIFIED",
    ),
    (DATA, "if c.sensitivity is Sensitivity.NONE", ""),
    (DATA, "for d in datasets if shown(d)}\n", "for d in datasets}\n"),
    (DATA, "if len(self.views) != ", "if len(self.views) > "),
    (DATA, "cursor = self._con.cursor()", "cursor = self._con"),
    (DATA, "elif isinstance(error, SPEAKING):", "else:"),
    (DATA, "duckdb.CatalogException)", "duckdb.CatalogException, duckdb.ConversionException)"),
    (DATA, "duckdb.CatalogException)", "duckdb.CatalogException, duckdb.InvalidInputException)"),
    (DATA, "hidden = set(access.columns_hidden_in(view))\n", "hidden: set[str] = set()\n"),
    (
        DATA,
        "list(needed) or [c.name for c in self._columns(view, hidden)]",
        "list(stored.columns)",
    ),
    (DATA, '"" if stored.time else f" WHERE {TO} IS NULL"', '""'),
    (DATA, '"" if stored.time else f" FILTER (WHERE {TO} IS NULL)"', '""'),
    (DATA, "CREATE TEMP VIEW", "CREATE OR REPLACE VIEW memory.main."),
    (DATA, "if c.name.lower() not in hidden]", "]"),
    (DATA, "for view in access.allowed_views:", "for view in self.views:"),
    (DATA, "        access.require_view(view)\n        stored", "        stored"),
    (DATA, "        access.require_view(view)\n        columns", "        columns"),
    (DATA, "if names.issuperset(stored.dataset.keys) else None", ""),
    (
        DATA,
        '"columns_not_shown": len(stored.dataset.columns) - len(columns)',
        '"columns_not_shown": [c.name for c in stored.dataset.columns if c not in columns]',
    ),
    (
        DATA,
        "c.name: c for c in self._columns(view, set(access.columns_hidden_in(view)))",
        "c.name: c for c in self.views[view].dataset.columns",
    ),
    (DATA, "frozenset(access.allowed_views), max_rows", "frozenset(self.views), max_rows"),
    (DATA, "max_rows=access.max_rows)", "max_rows=10**6)"),
    (DATA, "fetchmany(access.max_rows + 1)", "fetchmany(access.max_rows)"),
    (DATA, "rows[: access.max_rows]", "rows"),
    (DATA, "        for view in BOTH:\n            access.require_view(view)\n", ""),
    (DATA, "        for view in BOTH:\n", "        for view in list(BOTH)[:1]:\n"),
    (DATA, "        for view in BOTH:\n", "        for view in list(BOTH)[1:]:\n"),
    (DATA, "chosen[: access.max_rows]", "chosen"),
    (DATA, '"truncated": len(chosen) > access.max_rows', '"truncated": False'),
    (SERVER, "if ident.idp not in TRUSTED_ROLE_IDPS:", "if False:"),
    (SERVER, "if ident.idp not in TRUSTED_ROLE_IDPS:", "if ident.idp is None:"),
    (
        SERVER,
        "if ident.idp not in TRUSTED_ROLE_IDPS:",
        "if (ident.idp or '').lower() not in TRUSTED_ROLE_IDPS:",
    ),
    (
        SERVER,
        "ident = self.identity()",
        "ident = self.__dict__.setdefault('first', self.identity())",
    ),
    (
        SERVER,
        "    mcp.add_middleware(SourcePolicy(rules, audit, identity, frozenset(sources.views)))\n",
        "",
    ),
    (SERVER, "\\n\\n{PROTOCOL}", ""),
    (SERVER, "guidelines_attacher(guidelines or shipped())", "guidelines_attacher(shipped())"),
    (
        SERVER,
        "sources.query_sql, current_access(), sql)\n        return await with_guidelines(found)",
        "sources.query_sql, current_access(), sql)\n        return found",
    ),
    (
        POLICY,
        "views: [cmdb_ci, cmdb_applications, cmdb_application_items]",
        "views: [cmdb_ci, commvault_clients]",
    ),
    (
        POLICY,
        "describe_column, query_sql]\n"
        "    views: [cmdb_ci, cmdb_applications, cmdb_application_items]",
        "query_sql, get_reconciliation]\n    views: ['*']",
    ),
    (
        DATA,
        'if c.name == "owner" and c.sensitivity is Sensitivity.PII and',
        'if c.name == "owner" and',
    ),
    (
        DATA,
        'if c.name == "owner" and c.sensitivity is Sensitivity.PII and',
        "if c.sensitivity is Sensitivity.PII and",
    ),
    (DATA, " and c.name not in hidden\n", "\n"),
    (DATA, "if not usable.issuperset(needed):", "if False:"),
    (
        DATA,
        '("client_id", "host_name", "display_name", "ip", "os", "owner")',
        '("client_id", "host_name", "ip", "os", "owner")',
    ),
    (DATA, 'if not pivot.args.get("unpivot"):', "if False:"),
    (
        DATA,
        'if not pivot.args.get("unpivot"):',
        'if not pivot.args.get("unpivot") and pivot.args.get("group"):',
    ),
    (DATA, "stored.time if stored.time in names else None", "stored.time"),
    (DATA, "> MAX_ANSWER:", "> MAX_ANSWER * 2:"),
    (
        DATA,
        "nothing to interrupt.\n            if late.is_set():",
        "nothing to interrupt.\n            if False:",
    ),
    (DATA, "any(c.name == name and c.untrusted_text for", "any(c.untrusted_text for"),
    (DATA, "any(c.name == name and c.untrusted_text for", "any(c.name == name for"),
    (
        DATA,
        "texts = [n for n, kind in described if doubt and kind not in PLAIN]",
        'texts = [n for n, kind in described if doubt and kind == "VARCHAR"]',
    ),
    (SERVER, "return replace(ident, roles=()), Access", "return ident, Access"),
    (SERVER, "if locked != (True, False):", "if False:"),
    (SERVER, "if locked != (True, False):", "if locked is None or not locked[0]:"),
    (SERVER, "if locked != (True, False):", "if locked is None or locked[1]:"),
    (SERVER, ").fetchone() != (True,):", ").fetchone() == (False,):"),
    (SERVER, ").fetchone() != (True,):", ").fetchone() is None:"),
    (
        SERVER,
        "ident = self.identity()",
        "self.now = self.identity()\n        await asyncio.sleep(0)\n        ident = self.now",
    ),
]

if __name__ == "__main__":
    raise SystemExit(main(FAULTS, TESTS))
