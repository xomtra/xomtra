from hacore import confidence
from hacore.context import Context


def test_low_with_few_series_or_poor_coverage() -> None:
    ctx = Context(
        groups={"sensor.a": "kitchen", "sensor.b": "kitchen"}, drivers=frozenset({"person.x"})
    )
    few = confidence.assess(
        ["sensor.a", "sensor.a", "sensor.b", "weather.t"], ctx, exclude="weather.t"
    )
    assert few.series == 3
    assert few.entities == 2
    assert few.group_coverage == 1.0
    assert few.level == confidence.LOW
    # person.x is known to Home Assistant but not among the analysed series
    assert few.reasons == ["only 3 series analysed (< 30)", confidence.NO_PRESENCE]

    # a phone's presence among the analysed entities (drivers are the presence
    # entities, hacore.areas.load_drivers)
    many = ["person.jana", *(f"sensor.s{i}" for i in range(39))]
    presence = frozenset({"person.jana"})
    groups = dict.fromkeys(many[:36], "room")
    ok = confidence.assess(many, Context(groups=groups, drivers=presence))
    assert ok.level == confidence.NORMAL
    assert ok.ungrouped == many[36:]

    poor = confidence.assess(
        many, Context(groups=dict.fromkeys(many[:20], "room"), drivers=presence)
    )
    assert poor.level == confidence.LOW
    assert "50% of the entities have an area" in poor.reasons[0]
    assert "ungrouped" not in poor.as_dict()  # no entity names for readers


def test_low_without_an_analysed_presence_entity() -> None:
    """ADR 099: a well described installation without an observed presence entity is
    still low power (the occupancy drives most relations and is not estimated)."""
    many = [f"sensor.s{i}" for i in range(40)]
    groups = dict.fromkeys(many, "room")
    without = confidence.assess(many, Context(groups=groups))
    assert without.level == confidence.LOW
    assert without.reasons == [confidence.NO_PRESENCE]
    # a presence entity known to Home Assistant but not analysed does not count
    dropped = confidence.assess(many, Context(groups=groups, drivers=frozenset({"person.x"})))
    assert dropped.reasons == [confidence.NO_PRESENCE]
    with_presence = confidence.assess(
        [*many, "person.x"],
        Context(groups={**groups, "person.x": "room"}, drivers=frozenset({"person.x"})),
    )
    assert with_presence.level == confidence.NORMAL
    assert confidence.assess([], Context()).reasons == ["only 0 series analysed (< 30)"]
