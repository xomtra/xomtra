"""Seeded faults of the state of applications and of a key of two columns: is each seen?

    uv run python -m spike.server.tests.mutate_applications

Ends with 1 when a fault survives or no longer applies.
"""

from spike.commvault.tests.mutate_connector import main

STATES, SERVER = "spike/modules/applications.py", "spike/server/data.py"
STORE, CONTRACT = "spike/common/store.py", "spike/common/contract.py"
TESTS = [
    "spike/server/tests/test_applications_negative.py",
    "spike/common/tests/test_key_negative.py",
]
FAULTS = [
    (STATES, "FILTER (WHERE state = 'linked')", ""),
    (STATES, "WHEN i.ci_id IS NULL THEN 'no_ci'", "WHEN i.ci_id IS NULL THEN 'met'"),
    (
        STATES,
        "WHEN p.client_id IS NULL THEN 'link_to_confirm'",
        "WHEN p.client_id IS NULL THEN 'met'",
    ),
    (STATES, "WHEN p.ci_id IS NULL THEN 'no_link'", "WHEN p.ci_id IS NULL THEN 'link_to_confirm'"),
    (
        STATES,
        "JOIN application_items m USING (app_id)\nLEFT JOIN items",
        "JOIN application_items m USING (app_id)\nJOIN items",
    ),
    (STATES, "i.ci_id IS NULL OR (i.status", "(i.status"),
    (STATES, "'no_link', 'no_backup', 'broken'", "'no_link', 'no_backup'"),
    (STATES, "'no_link', 'no_backup', 'broken'", "'no_link', 'broken'"),
    (STATES, "'no_link', 'no_backup', 'broken'", "'no_backup', 'broken'"),
    (
        STATES,
        "WHEN bool_or(s.state <> 'met') THEN 'unknown'",
        "WHEN bool_and(s.state <> 'met') THEN 'unknown'",
    ),
    (
        STATES,
        "        WHEN a.app_id NOT IN (SELECT app_id FROM application_items) THEN 'unknown'\n",
        "",
    ),
    (STATES, "WHERE state <> 'met' ORDER", "WHERE state = 'broken' ORDER"),
    (STATES, "grace_hours: float = 12", "grace_hours: float = 12.001"),
    (STATES, "grace_hours: float = 12", "grace_hours: float = 11.999"),
    (
        SERVER,
        '(*BOTH["commvault_clients"][1], "plan_id")',
        '(*BOTH["commvault_clients"][1], "plan_id", "nothing")',
    ),
    (
        SERVER,
        '"cmdb_applications": ("applications", ("app_id", "status")),',
        '"cmdb_applications": ("applications", ("app_id", "status", "name")),',
    ),
    (SERVER, "        for view in APPLICATIONS:\n            access.require_view(view)\n", ""),
    (
        SERVER,
        "        for view in APPLICATIONS:\n            access",
        "        for view in BOTH:\n            access",
    ),
    (SERVER, "if state is not None and state not in STATES:", "if False:"),
    (
        SERVER,
        "The state must be one of {', '.join(STATES)}",
        "{state} is none of {', '.join(STATES)}",
    ),
    (SERVER, "if pulled is None or pulled[0] is None:", "if False:"),
    (
        SERVER,
        "self._join(cursor, access, APPLICATIONS)",
        "self._join(cursor, Access(max_rows=1), APPLICATIONS)",
    ),
    (
        SERVER,
        "[jobs.source, jobs.dataset.name],\n            ).fetchone()",
        "[jobs.source, 'plans'],\n            ).fetchone()",
    ),
    (
        SERVER,
        "applications.application_states(cursor, pulled[1])",
        "applications.application_states(cursor, pulled[1] - 1)",
    ),
    (
        SERVER,
        "applications.application_states(cursor, pulled[1])",
        "applications.application_states(cursor, pulled[1] + 1)",
    ),
    (
        SERVER,
        "applications.application_states(cursor, pulled[1])",
        "applications.application_states(cursor, pulled[1], grace_hours=48)",
    ),
    (
        SERVER,
        'sum(f["state"] == s for f in found) for s in STATES',
        'sum(f["state"] == s for f in found[: access.max_rows]) for s in STATES',
    ),
    (
        SERVER,
        'get(f["app_id"], [])} for f in chosen[: access.max_rows]',
        'get(f["app_id"], [])} for f in chosen',
    ),
    (
        SERVER,
        'for f in found if state in (None, f["state"])]',
        'for f in found[: access.max_rows] if state in (None, f["state"])]',
    ),
    (SERVER, '{"ci_id": reason["ci_id"], "state": reason["state"]}', "dict(reason)"),
    (
        SERVER,
        '            "untrusted_text": self._texts(("cmdb_applications", "app_id"), ',
        '            "untrusted_text": self._texts(',
    ),
    (STORE, 'f"row({names})"', 'f"concat({names})"'),
    (STORE, 'f"row({names})"', "f\"concat_ws(', ', {names})\""),
    (STORE, 'f"row({names})"', "f\"row(lower({names.split(', ')[0]}), {names.split(', ')[1]})\""),
    (STORE, "quoted(stored.dataset.keys, table)", "quoted(stored.dataset.keys[:1], table)"),
    (STORE, " FILTER (WHERE {some})", ""),
    (STORE, '" AND ".join(f\'"{name}" IS NOT NULL\'', '" OR ".join(f\'"{name}" IS NOT NULL\''),
    (CONTRACT, "not self.keys or", ""),
    (CONTRACT, "or len(set(self.keys)) != len(self.keys)", ""),
    (CONTRACT, "or not fit.issuperset(self.keys)", "or not fit & set(self.keys)"),
    (CONTRACT, "if c.required and c.loaded}", "if c.required}"),
    (CONTRACT, "if c.required and c.loaded}", "if c.loaded}"),
    (
        CONTRACT,
        "tuple(row[name] for name in self.keys)",
        "tuple(row[name] for name in self.keys[:1])",
    ),
    (
        CONTRACT,
        "tuple(row[name] for name in self.keys)",
        "tuple(sorted(row[name] for name in self.keys))",
    ),
    ("spike/commvault/client.py", "if len(dataset.keys) != 1:", "if False:"),
]

if __name__ == "__main__":
    raise SystemExit(main(FAULTS, TESTS))
