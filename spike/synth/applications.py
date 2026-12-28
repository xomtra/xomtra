"""Applications of the CMDB: which servers each one needs, some of them without a good backup.

The question behind them: which applications have no valid backup? The state of each is
planted in ``truth`` and follows from the data alone:

- ``invalid``: a server that needs a backup has none, or its last good one started too long ago;
- ``unknown``: otherwise, when for a server only the address says which client it is, or a
  person has to say whether it is backed up at all (it has no link and is no finding);
- ``valid``: otherwise, when some server needs a backup;
- ``not_concerned``: no active server needs one, or the application is retired.
"""

import random
from datetime import timedelta

from spike.synth.commcell import Row, Shape, Tables

GRACE = timedelta(hours=12)  # a backup may be this much older than the RPO of its plan
# What an application is made of: (group of servers, how many at most), and its state.
CASES: list[tuple[list[tuple[str, int]], str]] = [
    ([("good", 4)], "valid"),
    ([("good", 3), ("bad", 1)], "invalid"),
    ([("good", 2), ("exempt", 2)], "valid"),
    ([("bad", 2)], "invalid"),
    ([("good", 2), ("unsure", 1)], "unknown"),
    ([("unsure", 1), ("bad", 1)], "invalid"),
    ([("exempt", 2)], "not_concerned"),
    ([("good", 1), ("bad", 1)], "not_concerned"),  # this one is retired
]
RETIRED = len(CASES) - 1


def groups(shape: Shape, commcell: Tables, cmdb: Tables, truth: Tables) -> dict[str, list[str]]:
    """The CI by what their backup is worth at the end of the shape."""
    last: dict[int, int] = {}
    for job in commcell["jobs"]:
        if job["status"] == "completed":
            last[job["client_id"]] = max(job["start_utc"], last.get(job["client_id"], 0))
    hours = {p["plan_id"]: p["rpo_hours"] for p in commcell["plans"]}
    in_time = {
        c["client_id"]
        for c in commcell["clients"]
        if last.get(c["client_id"], 0)
        >= (shape.end - timedelta(hours=hours[c["plan_id"]]) - GRACE).timestamp()
    }
    links = {link["ci_id"]: link for link in truth["links"]}
    without = {f["ci_id"] for f in truth["findings"] if f["kind"] == "ci_without_backup"}
    found: dict[str, list[str]] = {"good": [], "bad": [], "unsure": [], "exempt": []}
    for ci in cmdb["items"]:
        link = links.get(ci["ci_id"])
        if ci["status"] == "retired" or not ci["backup_required"]:
            group = "exempt"
        elif link is None:
            group = "bad" if ci["ci_id"] in without else "unsure"
        elif link["key"] == "ip":
            group = "unsure"
        else:
            group = "good" if link["client_id"] in in_time else "bad"
        found[group].append(ci["ci_id"])
    return found


def make_applications(
    shape: Shape, commcell: Tables, cmdb: Tables, truth: Tables
) -> tuple[Tables, Tables]:
    """(the tables of the source, the true state of each application)"""
    rng = random.Random(f"applications-{shape.seed}")  # noqa: S311 (data, not a secret)
    servers = groups(shape, commcell, cmdb, truth)
    applications: list[Row] = []
    members: list[Row] = []
    states: list[Row] = []
    for number in range(1, max(2 * len(CASES), shape.clients // 5) + 1):
        case = (number - 1) % len(CASES)
        parts, state = CASES[case]
        if not all(servers[group] for group, _ in parts):
            continue  # a small shape may have no server of a group
        app_id = f"APP{number:04d}"
        applications.append(
            {
                "app_id": app_id,
                "name": f"application-{number:04d}",
                "owner": f"team-{rng.randint(1, 12):02d}@example.org",
                "status": "retired" if case == RETIRED else "active",
            }
        )
        states.append({"app_id": app_id, "state": state})
        for group, most in parts:
            count = min(rng.randint(1, most), len(servers[group]))
            # A server may belong to more than one application.
            members += [
                {"app_id": app_id, "ci_id": ci_id} for ci_id in rng.sample(servers[group], count)
            ]
    rng.shuffle(applications)
    rng.shuffle(members)
    tables = {"applications": applications, "application_items": members}
    return tables, {"applications": states}
