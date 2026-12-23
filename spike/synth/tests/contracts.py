"""The contracts of the synthetic reports, confirmed as we made the data ourselves."""

from spike.common.contract import Column, Dataset, Sensitivity, Type
from spike.synth.api import PREFIX

PII, NONE = Sensitivity.PII, Sensitivity.NONE
INTEGER, TEXT = Type.INTEGER, Type.TEXT


def column(
    name: str,
    kind: Type = INTEGER,
    who: Sensitivity = NONE,
    optional: bool = False,
    untrusted: bool = False,
) -> Column:
    return Column(name, kind, who, not optional, untrusted, True, "synthetic tests")


def dataset(name: str, key: str, *columns: Column) -> Dataset:
    return Dataset(name, PREFIX + name, key, columns)


CLIENTS = dataset(
    "clients",
    "client_id",
    column("client_id"),
    column("display_name", TEXT, untrusted=True),
    column("host_name", TEXT, untrusted=True),
    column("ip", TEXT),
    column("os", TEXT, untrusted=True),
    column("owner", TEXT, PII, untrusted=True),
    column("plan_id"),
)
PLANS = dataset(
    "plans",
    "plan_id",
    column("plan_id"),
    column("name", TEXT, untrusted=True),
    column("rpo_hours"),
    column("retention_days"),
)
JOBS = dataset(
    "jobs",
    "job_id",
    column("job_id"),
    column("client_id"),
    column("plan_id"),
    column("level", TEXT),
    column("status", TEXT),
    column("start_utc"),
    column("end_utc"),
    column("failure_code", optional=True),
    column("read_bytes", optional=True),
    column("written_bytes", optional=True),
)
STORAGE = dataset(
    "storage",
    "time_utc",
    column("time_utc"),
    column("pool", TEXT, untrusted=True),
    column("capacity_bytes"),
    column("free_bytes"),
)
ALL = (CLIENTS, PLANS, JOBS, STORAGE)
CI = Dataset(
    "ci",
    "cmdb.items",
    "ci_id",
    (
        column("ci_id", TEXT),
        column("name", TEXT, untrusted=True),
        column("fqdn", TEXT, optional=True, untrusted=True),
        column("ip", TEXT, optional=True),
        column("os", TEXT, optional=True, untrusted=True),
        column("owner", TEXT, PII, optional=True, untrusted=True),
        column("status", TEXT),
        column("backup_required", Type.BOOLEAN),
        # Nobody has confirmed what people write here.
        Column("description", TEXT),
    ),
)
APPLICATIONS = Dataset(
    "applications",
    "cmdb.applications",
    "app_id",
    (
        column("app_id", TEXT),
        column("name", TEXT, untrusted=True),
        column("owner", TEXT, PII, optional=True, untrusted=True),
        column("status", TEXT),
    ),
)
APPLICATION_ITEMS = Dataset(
    "application_items",
    "cmdb.application_items",
    ("app_id", "ci_id"),
    (column("app_id", TEXT), column("ci_id", TEXT)),
)
