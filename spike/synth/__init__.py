"""A synthetic backup environment and CMDB with known faults (ADR 137, step S1).

The same shape always gives the same data. What was planted is in the ``truth`` tables,
apart from the data, so that a module under test cannot read its own answers. Names and
addresses are placeholders; field names are our own, not those of a vendor.
"""

from spike.synth.applications import make_applications
from spike.synth.cmdb import make_cmdb
from spike.synth.commcell import Row, Shape, Tables, make_commcell

__all__ = ["Row", "Shape", "Tables", "make", "make_applications", "make_cmdb", "make_commcell"]


def make(shape: Shape) -> dict[str, Tables]:
    """``commcell`` and ``cmdb`` as sources give them, ``truth`` as planted."""
    commcell, faults = make_commcell(shape)
    cmdb, links = make_cmdb(shape, commcell["clients"])
    applications, states = make_applications(shape, commcell, cmdb, links)
    return {
        "commcell": commcell,
        "cmdb": cmdb | applications,
        "truth": faults | links | states,
    }
