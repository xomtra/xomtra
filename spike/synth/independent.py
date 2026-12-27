"""Faults between the backup side and the CMDB, written apart from the generator (ADR 166, 6).

The author of this file has read neither the rule that links a client with a configuration
item (CI), nor the connectors, nor ``cmdb.py``, nor the records of the former trials. What is
true about a case comes from the description of the data the author was given. The kinds of the
former trials are in ``development_faults.py`` and ``development_faults_2.py``; none of them is
repeated here. Every case starts from a pair without any fault, so what the generator planted
stays as it is.
"""

import random

from spike.synth.commcell import SYSTEMS, Row, Tables, address

CASES = 20  # of each kind
KINDS = (
    "other_short_name",
    "same_name_in_another_domain",
    "address_taken_over",
    "moved_and_handed_over",
)
SURE = {
    "other_short_name",
    "moved_and_handed_over",
}  # the client and the active CI are one server for certain
SPARE = 30_000_000  # numbers of addresses far from those of the generator


def clean_pairs(tables: dict[str, Tables]) -> list[tuple[Row, Row]]:
    """(client, CI) linked by the full name, equal in every attribute, in no finding."""
    clients = {c["client_id"]: c for c in tables["commcell"]["clients"]}
    items = {i["ci_id"]: i for i in tables["cmdb"]["items"]}
    findings = tables["truth"]["findings"]
    used = {f.get("client_id") for f in findings}, {f.get("ci_id") for f in findings}
    pairs = []
    for link in tables["truth"]["links"]:
        client, item = clients[link["client_id"]], items[link["ci_id"]]
        same = all(client[a] == item.get(a) for a in ("ip", "os", "owner"))
        free = link["client_id"] not in used[0] and link["ci_id"] not in used[1]
        if link["key"] == "fqdn" and item["status"] == "active" and same and free:
            pairs.append((client, item))
    return sorted(pairs, key=lambda pair: int(pair[0]["client_id"]))


class Planter:
    def __init__(self, tables: dict[str, Tables], seed: int) -> None:
        self.rng = random.Random(f"independent-third-{seed}")  # noqa: S311 (data)
        self.items = tables["cmdb"]["items"]
        self.links = tables["truth"]["links"]
        self.findings = tables["truth"]["findings"]
        self.number = max(int(i["ci_id"][2:]) for i in self.items)
        self.spare = SPARE
        self.cases: list[Row] = []

    def case(self, kind: str, client: Row, item: Row) -> None:
        self.cases.append({"kind": kind, "client_id": client["client_id"], "ci_id": item["ci_id"]})

    def spare_address(self) -> str:
        self.spare += 1
        return address(self.spare)

    def add_item(self, like: Row, **changes: object) -> Row:
        self.number += 1
        new = like | {"ci_id": f"CI{self.number:06d}"} | changes
        self.items.insert(self.rng.randrange(len(self.items) + 1), new)
        return new

    def unlink(self, client: Row) -> None:
        self.links[:] = [k for k in self.links if k["client_id"] != client["client_id"]]

    def other_system(self, row: Row) -> str:
        return self.rng.choice([s for s in SYSTEMS if s != row["os"]])

    def other_owner(self, row: Row) -> str:
        number = int(row["owner"].partition("@")[0].removeprefix("team-"))
        return f"team-{number % 12 + 1:02d}@example.org"

    def other_short_name(self, pairs: list[tuple[Row, Row]]) -> None:
        """The CI keeps an old short name that says nothing; the full name and address are right.

        The system was upgraded without a word to the CMDB, and that is the finding.
        """
        for client, item in pairs:
            item["name"] = f"asset-{item['ci_id'][2:]}"
            item["os"] = self.other_system(client)
            ids = {"client_id": client["client_id"], "ci_id": item["ci_id"]}
            self.findings.append({"kind": "attribute_differs"} | ids | {"attribute": "os"})
            self.case("other_short_name", client, item)

    def same_name_in_another_domain(self, pairs: list[tuple[Row, Row]]) -> None:
        """The CI is of another server: the same short name in another domain and network.

        Nobody backs that one up and the client has no CI, although the system and the owner fit.
        """
        for client, item in pairs:
            self.unlink(client)
            item["fqdn"] = f"{client['display_name']}.branch.example.org"
            item["ip"] = self.spare_address()
            item["backup_required"] = True
            self.findings.append({"kind": "client_without_ci", "client_id": client["client_id"]})
            self.findings.append({"kind": "ci_without_backup", "ci_id": item["ci_id"]})
            self.case("same_name_in_another_domain", client, item)

    def address_taken_over(self, pairs: list[tuple[Row, Row]]) -> None:
        """The CI is gone and a server of quite another name now has its address in the CMDB.

        They are two servers, but only a person can tell: no link, no finding.
        """
        for client, item in pairs:
            self.items[:] = [i for i in self.items if i["ci_id"] != item["ci_id"]]
            self.unlink(client)
            name = f"gateway-{self.number + 1}"
            new = self.add_item(
                item,
                name=name,
                fqdn=f"{name}.example.org",
                os=self.other_system(client),
                owner=self.other_owner(client),
                backup_required=True,
            )
            self.case("address_taken_over", client, new)

    def moved_and_handed_over(self, pairs: list[tuple[Row, Row]]) -> None:
        """The server moved to another network and team; the CMDB still says the old ones."""
        for client, item in pairs:
            client["ip"], client["owner"] = self.spare_address(), self.other_owner(client)
            ids = {"client_id": client["client_id"], "ci_id": item["ci_id"]}
            for attribute in ("ip", "owner"):
                self.findings.append({"kind": "attribute_differs"} | ids | {"attribute": attribute})
            self.case("moved_and_handed_over", client, item)


def plant(tables: dict[str, Tables], seed: int) -> list[Row]:
    """Changes the tables and their truth in place, returns the cases."""
    pairs = clean_pairs(tables)
    if len(pairs) < CASES * len(KINDS):
        raise ValueError(f"{len(pairs)} pairs without a fault, {CASES * len(KINDS)} needed")
    planter = Planter(tables, seed)
    chosen = planter.rng.sample(pairs, CASES * len(KINDS))
    for index, kind in enumerate(KINDS):
        getattr(planter, kind)(chosen[index * CASES : (index + 1) * CASES])
    return planter.cases
