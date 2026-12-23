"""The CMDB side: configuration items (CI) of the same servers, with planted differences.

Three findings of the reconciliation (ADR 138, E-REC): a CI without a backup, a client
missing from the CMDB, a different attribute. And cases that look like one and are none:
a retired CI, a CI that needs no backup.
"""

import random

from spike.synth.commcell import SYSTEMS, Row, Shape, Tables, address

# First numbers of the addresses that belong to no client, apart for any size of a shape.
MOVED, TWINS, NEW = 1_000_000, 2_000_000, 3_000_000

# How a client is found in the CMDB, from sure to unsure: (key, weight).
KEYS = [("fqdn", 70), ("short_name", 15), ("ip", 10), ("ambiguous", 5)]


def make_ci(client: Row, ci_id: int) -> Row:
    return {
        "ci_id": f"CI{ci_id:06d}",
        "name": client["display_name"],
        "fqdn": client["host_name"],
        "ip": client["ip"],
        "os": client["os"],
        "owner": client["owner"],
        "status": "active",
        "backup_required": True,
        "description": "Synthetic server",
    }


def make_cmdb(shape: Shape, clients: list[Row]) -> tuple[Tables, Tables]:
    """(the table of the source, the true links and findings)"""
    rng = random.Random(f"cmdb-{shape.seed}")  # noqa: S311 (data, not a secret)
    share = max(3, shape.clients // 10)
    order = rng.sample(clients, len(clients))
    missing, differing = order[:share], {c["client_id"] for c in order[share : 2 * share]}
    items: list[Row] = []
    links: list[Row] = []
    findings: list[Row] = [
        {"kind": "client_without_ci", "client_id": c["client_id"]} for c in missing
    ]
    for client in order[share:]:
        ci = make_ci(client, len(items) + 1)
        items.append(ci)
        if client["client_id"] in differing:
            # Found by its name for sure, so that only the attribute differs.
            key = "fqdn"
            attribute = rng.choice(["os", "owner", "ip"])
            ci[attribute] = {
                "os": rng.choice([s for s in SYSTEMS if s != client["os"]]),
                "owner": "team-99@example.org",
                "ip": address(MOVED + client["client_id"]),
            }[attribute]
            findings.append(
                {
                    "kind": "attribute_differs",
                    "client_id": client["client_id"],
                    "ci_id": ci["ci_id"],
                    "attribute": attribute,
                }
            )
        else:
            key = rng.choices([k for k, _ in KEYS], [w for _, w in KEYS])[0]
        links.append({"client_id": client["client_id"], "ci_id": ci["ci_id"], "key": key})
        if key in ("short_name", "ambiguous"):
            ci["name"] = ci["name"].upper()
            del ci["fqdn"]
        if key == "ip":
            ci["name"] = f"renamed-{client['client_id']:05d}"
            ci["fqdn"] = f"{ci['name']}.example.org"
        if key == "ambiguous":  # a retired namesake: only the address tells them apart
            twin = ci | {"ci_id": f"CI{len(items) + 1:06d}", "status": "retired"}
            twin["ip"] = address(TWINS + client["client_id"])
            items.append(twin)
    for index in range(3 * share):
        host = f"new-{index:05d}"
        ci = make_ci(
            {
                "display_name": host,
                "host_name": f"{host}.example.org",
                "ip": address(NEW + index),
                "os": rng.choice(SYSTEMS),
                "owner": f"team-{rng.randint(1, 12):02d}@example.org",
            },
            len(items) + 1,
        )
        ci["status"] = "retired" if index % 3 == 1 else "active"
        ci["backup_required"] = index % 3 != 2
        items.append(ci)
        if index % 3 == 0:
            findings.append({"kind": "ci_without_backup", "ci_id": ci["ci_id"]})
    rng.shuffle(items)
    return {"items": items}, {"links": links, "findings": findings}
