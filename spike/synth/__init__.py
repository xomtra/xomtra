"""A synthetic backup environment and CMDB with known faults (ADR 137, step S1).

The same shape always gives the same data. What was planted is in the ``truth`` tables,
apart from the data, so that a module under test cannot read its own answers. Names and
addresses are placeholders; field names are our own, not those of a vendor.
"""

from collections.abc import Callable

from spike.synth.applications import make_applications
from spike.synth.cmdb import make_cmdb
from spike.synth.commcell import Row, Shape, Tables, make_commcell

__all__ = [
    "CASES", "Plant", "Row", "Shape", "Tables",
    "make", "make_applications", "make_cmdb", "make_commcell",
]  # fmt: skip

# Changes ``commcell``, ``cmdb`` and ``truth`` where they are, and gives its cases back: rows
# with ``kind`` and with the ``client_id``, the ``ci_id`` or both that belong to the case.
Plant = Callable[[dict[str, Tables], int], list[Row]]
CASES = 20  # the fewest of each kind (ADR 166)


def make(shape: Shape, plant: Plant | None = None) -> dict[str, Tables]:
    """``commcell`` and ``cmdb`` as sources give them, ``truth`` as planted.

    ``plant`` adds the errors of another author; it may change clients but not which there are."""
    commcell, faults = make_commcell(shape)
    cmdb, links = make_cmdb(shape, commcell["clients"])
    if plant:
        before = [c["client_id"] for c in commcell["clients"]]
        jobs = [dict(j) for j in commcell["jobs"]]
        cases = plant({"commcell": commcell, "cmdb": cmdb, "truth": links}, shape.seed)
        items = [i["ci_id"] for i in cmdb["items"]]
        if [c["client_id"] for c in commcell["clients"]] != before or commcell["jobs"] != jobs:
            raise ValueError("the planted errors changed which clients or jobs there are")
        if len(set(items)) != len(items):
            raise ValueError("the planted errors gave two CI one id")
        faults = faults | {"independent": cases}
    applications, states = make_applications(shape, commcell, cmdb, links)
    return {
        "commcell": commcell,
        "cmdb": cmdb | applications,
        "truth": faults | links | states,
    }
