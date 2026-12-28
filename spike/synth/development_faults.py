"""Faults between the backup side and the CMDB for development.

They were the independent part of the first trial (ADR 166, 6). After it everybody may read
and tune against them, so they no longer count as independent; the current ones are in
``independent.py``. Every case starts from a pair without any fault, so what the generator
planted stays as it is.
"""

import random

from spike.synth.commcell import Row, Tables, address

CASES = 20  # of each kind
KINDS = ("spelling_and_stale", "swapped_addresses", "one_digit_off", "replaced_server")
SYSTEMS = ["Linux A 9", "Linux B 12", "Windows Server A", "Windows Server B"]
OLDER = {"Linux A 9": "Linux A 8", "Linux B 12": "Linux B 11"}
SPARE = 10_000_000  # numbers of addresses far from those of the generator


def clean_pairs(tables: dict[str, Tables]) -> list[tuple[Row, Row]]:
    """(client, CI) linked by the full name, equal in every attribute, in no finding."""
    clients = {c["client_id"]: c for c in tables["commcell"]["clients"]}
    items = {i["ci_id"]: i for i in tables["cmdb"]["items"]}
    findings = tables["truth"]["findings"]
    used = {f.get("client_id") for f in findings}, {f.get("ci_id") for f in findings}
    pairs = []
    for link in tables["truth"]["links"]:
        client, item = clients[link["client_id"]], items[link["ci_id"]]
        known = link["client_id"] in used[0] or link["ci_id"] in used[1]
        same = all(client[a] == item.get(a) for a in ("ip", "os", "owner"))
        if link["key"] == "fqdn" and item["status"] == "active" and same and not known:
            pairs.append((client, item))
    return sorted(pairs, key=lambda pair: int(pair[0]["client_id"]))


class Planter:
    def __init__(self, tables: dict[str, Tables], seed: int) -> None:
        self.rng = random.Random(f"independent-faults-{seed}")  # noqa: S311 (data)
        self.items = tables["cmdb"]["items"]
        self.links = tables["truth"]["links"]
        self.findings = tables["truth"]["findings"]
        self.number = max(int(i["ci_id"][2:]) for i in self.items)
        self.cases: list[Row] = []

    def case(self, kind: str, client: Row, item: Row) -> None:
        self.cases.append({"kind": kind, "client_id": client["client_id"], "ci_id": item["ci_id"]})

    def differs(self, client: Row, item: Row, attribute: str) -> None:
        ids = {"client_id": client["client_id"], "ci_id": item["ci_id"]}
        self.findings.append({"kind": "attribute_differs"} | ids | {"attribute": attribute})

    def add_item(self, like: Row, **changes: object) -> Row:
        self.number += 1
        new = like | {"ci_id": f"CI{self.number:06d}", "ip": address(SPARE + self.number)}
        new |= changes
        self.items.insert(self.rng.randrange(len(self.items) + 1), new)
        return new

    def spelling_and_stale(self, pairs: list[tuple[Row, Row]]) -> None:
        """The full name and one attribute are only spelled differently, another one is wrong."""
        for index, (client, item) in enumerate(pairs):
            if index % 2:
                client["host_name"] = client["host_name"].upper()
            else:
                item["fqdn"] = item["fqdn"].upper() + "."
            if client["os"] in OLDER:
                item["os"] = OLDER[client["os"]]
                item["owner"] = item["owner"].upper()
                self.differs(client, item, "os")
            else:
                item["os"] = item["os"].lower().replace(" ", "  ")
                team = int(client["owner"][5:7])
                item["owner"] = client["owner"].replace(f"{team:02d}", f"{team + 20:02d}", 1)
                self.differs(client, item, "owner")
            self.case("spelling_and_stale", client, item)

    def swapped_addresses(self, pairs: list[tuple[Row, Row]]) -> None:
        """Two servers have each other's address in the CMDB; the names are right."""
        for left, right in zip(pairs[::2], pairs[1::2], strict=True):
            left[1]["ip"], right[1]["ip"] = right[1]["ip"], left[1]["ip"]
            for client, item in (left, right):
                self.differs(client, item, "ip")
                self.case("swapped_addresses", client, item)

    def one_digit_off(self, pairs: list[tuple[Row, Row]]) -> None:
        """The CI is gone, and another server without a backup differs in one digit of the name."""
        for client, item in pairs:
            self.items.remove(item)
            self.links[:] = [k for k in self.links if k["ci_id"] != item["ci_id"]]
            role, digits = client["display_name"].split("-")
            place = self.rng.randrange(2)  # the first two digits are 0 for every client
            other = f"{role}-{digits[:place]}{self.rng.randint(1, 9)}{digits[place + 1 :]}"
            new = self.add_item(
                item,
                name=other,
                fqdn=f"{other}.example.org",
                os=self.rng.choice([s for s in SYSTEMS if s != client["os"]]),
                owner=f"team-{int(client['owner'][5:7]) % 12 + 1:02d}@example.org",
                backup_required=True,
            )
            self.findings.append({"kind": "client_without_ci", "client_id": client["client_id"]})
            self.findings.append({"kind": "ci_without_backup", "ci_id": new["ci_id"]})
            self.case("one_digit_off", client, new)

    def replaced_server(self, pairs: list[tuple[Row, Row]]) -> None:
        """The retired predecessor is still there under the same full name."""
        for client, item in pairs:
            system = self.rng.choice([s for s in SYSTEMS if s != client["os"]])
            self.add_item(item, os=system, status="retired")
            for link in self.links:
                if link["ci_id"] == item["ci_id"]:
                    link["key"] = "ambiguous"
            self.case("replaced_server", client, item)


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
