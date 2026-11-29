"""Independent negative tests: tzdata files that are no IANA zone (ADR 108 part 1b, ADR 104).

``valid()`` accepts any name ``ZoneInfo`` can load from the zone directory. Besides the
zones that directory holds aliases and copies that are no IANA name: ``localtime`` (a
link to the container's ``/etc/localtime``, the image's UTC), ``posixrules`` and the
``posix/`` and ``right/`` trees (``right/`` counts leap seconds). From Home Assistant or
``XOMTRA_TIMEZONE`` such a name would be taken; Postgres refuses some of them, so the
record fails again at every read. A temporary zone directory keeps the test independent
of the tzdata of the host.
"""

from __future__ import annotations

import shutil
import zoneinfo
from collections.abc import Iterator
from pathlib import Path

import pytest

from hacore import timezone as tz

REAL = "Europe/Prague"


@pytest.fixture
def tzpath(tmp_path: Path) -> Iterator[Path]:
    """A zone directory with a real zone and the extra files of Debian's tzdata."""
    data = None
    for base in (*zoneinfo.TZPATH, *_tzdata_dirs()):
        candidate = Path(base) / REAL
        if candidate.is_file():
            data = candidate.read_bytes()
            break
    if data is None:
        pytest.skip("no zone file of Europe/Prague found")
    for name in (REAL, "localtime", "posixrules", f"posix/{REAL}", f"right/{REAL}"):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    zoneinfo.reset_tzpath([str(tmp_path)])
    zoneinfo.ZoneInfo.clear_cache()
    try:
        yield tmp_path
    finally:
        zoneinfo.reset_tzpath()
        zoneinfo.ZoneInfo.clear_cache()
        shutil.rmtree(tmp_path, ignore_errors=True)


def _tzdata_dirs() -> list[str]:
    try:
        import tzdata

        return [str(Path(tzdata.__file__).parent / "zoneinfo")]
    except ImportError:
        return []


def test_the_real_zone_stays_valid(tzpath: Path) -> None:
    assert tz.valid(REAL) == REAL


@pytest.mark.xfail(
    strict=True,
    reason="finding (low): valid() takes tzdata files that are no IANA zone name "
    "(localtime, posixrules, posix/, right/); from Home Assistant 'localtime' means "
    "the container's UTC under the source ha, right/ is off by the leap seconds",
)
@pytest.mark.parametrize("name", ["localtime", "posixrules", f"posix/{REAL}", f"right/{REAL}"])
def test_tzdata_files_that_are_no_zone_are_refused(tzpath: Path, name: str) -> None:
    assert tz.valid(name) is None


@pytest.mark.xfail(strict=True, reason="same finding: the name reaches the resolver")
@pytest.mark.parametrize("name", ["localtime", f"right/{REAL}"])
def test_home_assistant_cannot_name_the_containers_local_time(tzpath: Path, name: str) -> None:
    store = tz.MemoryTimeZoneStore(tz.Stored(ha=name))
    found = tz.Resolver("", store, os_tz=lambda: None).get()
    assert found.source == "fallback"
