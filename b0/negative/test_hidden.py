"""The comparison itself, without a stand."""

from hidden import compare, places, plain, split_known
from state import outgrows


def test_equal_stands_have_no_leak() -> None:
    assert compare({"a": "1"}, {"a": "1"}, {"a": "1"}) == ([], [])


def test_difference_of_the_twin_is_a_leak() -> None:
    assert compare({"a": "1"}, {"a": "1"}, {"a": "2"}) == (["a"], [])


def test_answer_only_the_twin_has_is_a_leak() -> None:
    assert compare({}, {}, {"a": "1"}) == (["a"], [])


def test_noise_is_reported_not_compared() -> None:
    assert compare({"a": "1"}, {"a": "2"}, {"a": "3"}) == ([], ["a"])


def test_place_drops_the_row() -> None:
    keys = ["system: pg_class@x | t1#1 | reltuples", "system: pg_class@x | t2#1 | reltuples"]
    assert places(keys) == ["system: pg_class@x . reltuples"]


def test_unique_names_are_equal_between_stands() -> None:
    one = "file 01a2a24b-266f-7be8-b34f-5810953abc2c at 127.0.0.1:4711"
    two = "file 01a2a24b-481b-7d6e-97da-e15b94844e16 at 127.0.0.1:4712"
    assert plain(one) == plain(two)


def test_a_counter_that_jumps_is_not_noise() -> None:
    assert outgrows(["10", "11", "12", "90"])
    assert outgrows(["0/10", "0/20", "0/30", "1/0"])
    assert outgrows(["700:700:", "701:701:", "702:702:", "760:760:"])


def test_a_counter_that_goes_on_as_before_is_noise() -> None:
    assert not outgrows(["10", "12", "14", "16"])
    assert not outgrows(["a", "b", "c", "d"])
    assert not outgrows([None, "1", "2", "90"])


def test_order_of_random_values_is_not_compared() -> None:
    row = "system: pg_stats@c001 | lake|ducklake_data_file|encryption_key#1 | "
    base = {row + "histogram_bounds": "{a,b}", row + "correlation": "1.0"}
    repeat = {row + "histogram_bounds": "{c,d}", row + "correlation": "1.0"}
    twin = {row + "histogram_bounds": "{e,f}", row + "correlation": "0.5"}
    assert compare(base, repeat, twin) == ([], sorted(base))


def test_order_of_equal_values_is_compared() -> None:
    row = "system: pg_stats@c001 | lake|ducklake_column|column_name#1 | "
    base = {row + "histogram_bounds": "{a,b}", row + "correlation": "1.0"}
    assert compare(base, base, base | {row + "correlation": "0.5"})[0] == [row + "correlation"]


def test_only_named_differences_are_known() -> None:
    known = "system: pg_class@c001 | pg_database#1 | relpages"
    found = ["system: pg_class@c001 | ducklake_table#1 | relpages", "attempt: pg.other_databases"]
    leaks, named = split_known([known, *found])
    assert leaks == found
    assert [key for keys in named.values() for key in keys] == [known]
