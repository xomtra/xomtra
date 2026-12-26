"""Faults between the backup side and the CMDB, written apart from the generator (ADR 166, 6).

The author of this file has not seen the rule that links a client with a configuration item
(CI), nor how the generator plants its own faults, nor how the first trial ended. The kinds
of that trial are in ``development_faults.py``; none of them is repeated here. Every case
starts from a pair without any fault, so what the generator planted stays as it is.

What is true about a case, also where the address decides, comes from the description of the
data the author was given. ``spike/evaluation/independent.py`` holds the questions of the same
independent part, not the rule.
"""

import ipaddress
import random

from spike.synth.commcell import ROLES, SYSTEMS, Row, Tables, address

CASES = 20  # of each kind
KINDS = ("address_decides", "cloned_client", "same_number_other_role", "other_notation")
SPARE = 20_000_000  # numbers of addresses far from those of the generator
MARKS = ("-", "_", ", ", "/")  # between the words of an operating system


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


def team(row: Row) -> int:
    """5 of ``team-05@example.org``."""
    return int(row["owner"].partition("@")[0].removeprefix("team-"))


class Planter:
    def __init__(self, tables: dict[str, Tables], seed: int) -> None:
        self.rng = random.Random(f"independent-faults-2-{seed}")  # noqa: S311 (data)
        self.items = tables["cmdb"]["items"]
        self.links = tables["truth"]["links"]
        self.findings = tables["truth"]["findings"]
        self.number = max(int(i["ci_id"][2:]) for i in self.items)
        self.spare = SPARE
        self.cases: list[Row] = []

    def case(self, kind: str, client: Row, item: Row | None) -> None:
        ids = {"client_id": client["client_id"]} | ({"ci_id": item["ci_id"]} if item else {})
        self.cases.append({"kind": kind} | ids)

    def add_item(self, like: Row, **changes: object) -> Row:
        self.number += 1
        new = like | {"ci_id": f"CI{self.number:06d}", "ip": self.spare_address()} | changes
        self.items.insert(self.rng.randrange(len(self.items) + 1), new)
        return new

    def spare_address(self) -> str:
        self.spare += 1
        return address(self.spare)

    def unlink(self, client: Row) -> None:
        self.links[:] = [k for k in self.links if k["client_id"] != client["client_id"]]

    def remove_item(self, item: Row) -> None:
        self.items[:] = [i for i in self.items if i["ci_id"] != item["ci_id"]]

    def other_system(self, row: Row) -> str:
        return self.rng.choice([s for s in SYSTEMS if s != row["os"]])

    def other_owner(self, row: Row) -> str:
        return f"team-{team(row) % 12 + 1:02d}@example.org"

    def address_decides(self, pairs: list[tuple[Row, Row]]) -> None:
        """Two active CIs have the full name; the one with the right address looks worse.

        The other one equals the client in the operating system and the owner.
        """
        for index, (client, item) in enumerate(pairs):
            self.add_item(item)
            attribute = ("os", "owner")[index % 2]
            other = self.other_system if attribute == "os" else self.other_owner
            item[attribute] = other(client)
            for link in self.links:
                if link["client_id"] == client["client_id"]:
                    link["key"] = "ambiguous"
            ids = {"client_id": client["client_id"], "ci_id": item["ci_id"]}
            self.findings.append({"kind": "attribute_differs"} | ids | {"attribute": attribute})
            self.case("address_decides", client, item)

    def cloned_client(self, pairs: list[tuple[Row, Row]]) -> None:
        """Two clients report one full name and the only CI has the address of neither."""
        for (client, item), (clone, gone) in zip(pairs[::2], pairs[1::2], strict=True):
            self.remove_item(gone)
            clone["host_name"], clone["os"] = client["host_name"], client["os"]
            item["ip"] = self.spare_address()
            self.unlink(client)
            self.unlink(clone)
            self.case("cloned_client", client, item)
            self.case("cloned_client", clone, None)

    def same_number_other_role(self, pairs: list[tuple[Row, Row]]) -> None:
        """The CI is gone; another server without a backup has the number, system and owner."""
        for client, item in pairs:
            self.remove_item(item)
            self.unlink(client)
            role, number = client["display_name"].split("-")
            name = f"{self.rng.choice([r for r in ROLES if r != role])}-{number}"
            new = self.add_item(item, name=name, fqdn=f"{name}.example.org", backup_required=True)
            self.findings.append({"kind": "client_without_ci", "client_id": client["client_id"]})
            self.findings.append({"kind": "ci_without_backup", "ci_id": new["ci_id"]})
            self.case("same_number_other_role", client, new)

    def other_notation(self, pairs: list[tuple[Row, Row]]) -> None:
        """Every attribute is written in another way and none of them differs."""
        for index, (client, item) in enumerate(pairs):
            item["os"] = item["os"].replace(" ", MARKS[index % len(MARKS)])
            name = f"Team {team(item):02d}"
            item["owner"] = (f"{name} <{item['owner']}>", f'"{name}" <{item["owner"]}>')[index % 2]
            ip = ipaddress.ip_address(item["ip"])
            item["ip"] = f"{ip}/32" if ip.version == 4 else ip.exploded.upper()
            self.case("other_notation", client, item)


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
