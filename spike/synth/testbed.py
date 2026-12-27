"""An invented CMDB around the clients of a test backup server, as SQL for PostgreSQL.

A test backup server is small, so the cases are counted, not drawn (ADR 138, B): at least
three clients missing from the CMDB, three with another system, three servers without a
backup. Everything but the name, the address and the system of a client is made up.

The files hold the names of real clients. They are for the machine of the test only: they are
readable by their owner alone and are not written into a git repository.
"""

import argparse
import json
import os
import random
from pathlib import Path
from unicodedata import category

from spike.synth.commcell import SYSTEMS, Row, Tables

ENOUGH, CASES = 10, 3
READER = "xomtra_read"
# Text for all but yes and no: a type such as ``inet`` writes a value in its own way, and then
# what is in the source is no longer what the generator gave and is compared with.
TABLES = {
    "items": "ci_id text PRIMARY KEY, name text NOT NULL, fqdn text, ip text, os text, "
    "owner text, status text NOT NULL, backup_required boolean NOT NULL, description text",
    "applications": "app_id text PRIMARY KEY, name text NOT NULL, owner text, status text NOT NULL",
    "application_items": "app_id text REFERENCES cmdb.applications, "
    "ci_id text REFERENCES cmdb.items, PRIMARY KEY (app_id, ci_id)",
}


def make_testbed(clients: list[Row], seed: int = 1) -> tuple[Tables, Tables]:
    """(the tables of the CMDB, what was planted). ``host_name``, ``ip`` and ``os`` may miss."""
    if len({c["client_id"] for c in clients}) < max(ENOUGH, len(clients)):
        raise ValueError(f"at least {ENOUGH} different clients, each of them once")
    rng = random.Random(f"testbed-{seed}")  # noqa: S311 (data, not a secret)
    share = max(CASES, len(clients) // 10)
    order = rng.sample(clients, len(clients))
    # Only a client that is found for sure can show that nothing but its system differs.
    sure = [c for c in order if "." in (c.get("host_name") or "") and c.get("os")]
    if len(sure) < share:
        raise ValueError(f"at least {share} clients need a full name (FQDN) and a system")
    differing = {c["client_id"] for c in sure[:share]}
    missing = {
        c["client_id"] for c in [c for c in order if c["client_id"] not in differing][:share]
    }
    items: list[Row] = []
    findings: list[Row] = []
    links: list[Row] = []

    def add(name: str, **more: object) -> str:
        items.append(
            {
                "ci_id": f"CI{len(items) + 1:06d}",
                "name": name,
                "owner": f"team-{rng.randint(1, 12):02d}@example.org",
                "status": "active",
                "backup_required": True,
                "description": "Invented for a test",
            }
            | more
        )
        return str(items[-1]["ci_id"])

    for client in order:
        client_id = client["client_id"]
        if client_id in missing:
            findings.append({"kind": "client_without_ci", "client_id": client_id})
            continue
        known = {"fqdn": client.get("host_name"), "ip": client.get("ip"), "os": client.get("os")}
        if client_id in differing:
            known["os"] = rng.choice([s for s in SYSTEMS if s != client["os"]])
        ci_id = add(client["display_name"], **known)
        links.append({"client_id": client_id, "ci_id": ci_id})
        if client_id in differing:
            findings.append(
                {
                    "kind": "attribute_differs",
                    "client_id": client_id,
                    "ci_id": ci_id,
                    "attribute": "os",
                }
            )
    backed_up = [str(link["ci_id"]) for link in links]
    bare, exempt = [], []
    for number in range(share):
        host = f"new-{number:05d}"
        bare.append(add(host, fqdn=f"{host}.example.org", os=rng.choice(SYSTEMS)))
        findings.append({"kind": "ci_without_backup", "ci_id": bare[-1]})
        # Two that look like a finding and are none.
        exempt.append(add(f"exempt-{number:05d}", backup_required=False))
        exempt.append(add(f"retired-{number:05d}", status="retired"))

    applications: list[Row] = []
    members: list[Row] = []
    kinds = [[backed_up], [backed_up, bare], [bare], [exempt], []]
    for number in range(max(2 * len(kinds), len(clients) // 5)):
        app_id = f"APP{number + 1:04d}"
        applications.append(
            {
                "app_id": app_id,
                "name": f"application-{number + 1:04d}",
                "owner": f"team-{rng.randint(1, 12):02d}@example.org",
                "status": "active",
            }
        )
        for group in kinds[number % len(kinds)]:
            chosen = rng.sample(group, min(len(group), rng.randint(1, 3)))
            members += [{"app_id": app_id, "ci_id": ci_id} for ci_id in chosen]
    tables = {"items": items, "applications": applications, "application_items": members}
    return tables, {"links": links, "findings": findings}


def literal(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return str(value).lower()
    text = str(value)
    # Any space may be there, a line break or a character that nobody sees may not.
    if not all(c.isprintable() or c == "\t" or category(c) == "Zs" for c in text):
        raise ValueError("a value holds a character that cannot be printed")
    return "'" + text.replace("'", "''") + "'"


def to_sql(tables: Tables) -> str:
    """A new schema ``cmdb``, all or nothing. The account that reads it must be there."""
    lines = ["BEGIN;", "SET LOCAL standard_conforming_strings = on;", "CREATE SCHEMA cmdb;"]
    for name, columns in TABLES.items():
        lines.append(f"CREATE TABLE cmdb.{name} ({columns});")
        for row in tables[name]:
            values = ", ".join(literal(value) for value in row.values())
            lines.append(f"INSERT INTO cmdb.{name} ({', '.join(row)}) VALUES ({values});")  # noqa: S608
    lines.append(f"GRANT USAGE ON SCHEMA cmdb TO {READER};")
    lines.append(f"GRANT SELECT ON ALL TABLES IN SCHEMA cmdb TO {READER};")
    return "\n".join([*lines, "COMMIT;", ""])


def write(folder: Path, clients: list[Row], seed: int = 1) -> None:
    folder = folder.resolve()
    if any((parent / ".git").exists() for parent in (folder, *folder.parents)):
        raise ValueError("names of real clients must not be written into a git repository")
    tables, truth = make_testbed(clients, seed)
    texts = {"cmdb.sql": to_sql(tables), "truth.json": json.dumps(truth, indent=1) + "\n"}
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in texts.items():
        # Never over a file that is there: it could be readable for others.
        handle = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with open(handle, "w", encoding="utf-8") as file:
            file.write(text)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clients", type=Path, required=True, help="JSON lines, one per client")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    lines = args.clients.read_text(encoding="utf-8").splitlines()
    write(args.out, [json.loads(line) for line in lines if line.strip()], args.seed)


if __name__ == "__main__":
    main()
