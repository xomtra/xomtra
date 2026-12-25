"""The author's part of the test questions over synthetic data (ADR 166, points 4 and 6).

Of the 35 questions for a source 23 come from here. The other 12 are written by a session that
has not seen these templates; ``assemble`` puts both parts together and refuses a set that
breaks the rules. The seed is chosen once, after the freeze, so every seed of the default shape
has to give a whole set. As in ``development`` the answers are counted from the tables of the
generator, never asked of the lake.
"""

import random
import re
from collections import Counter
from collections.abc import Callable, Sequence
from itertools import chain

from spike.evaluation.criteria import Criteria
from spike.evaluation.development import (
    CLIENT,
    DAY,
    LINKED,
    NAME,
    ROLE,
    VALID,
    WHY,
    Backups,
    Cmdb,
    QuestionSet,
    at,
    compare,
    options,
    top,
)
from spike.evaluation.questions import COUNTED, Cause, Question, check_set
from spike.synth import Row, Shape, Tables
from spike.synth.commcell import GIB

# How many questions of each type a part has. Together they are the 5 of ADR 138.
AUTHOR = {1: 3, 2: 3, 3: 3, 4: 3, 5: 3, 6: 4, 7: 4}
INDEPENDENT = {1: 2, 2: 2, 3: 2, 4: 2, 5: 2, 6: 1, 7: 1}
# So that both parts keep the 4 of ADR 138 without knowing of each other.
PER_CLUSTER = 2
EVENTS = {"failure_streak": "failing", "backup_stopped": "stopped"}
MORE = "Answer higher, lower or equal."


class _Set(QuestionSet):
    """The questions of one source, and whom they are about."""

    def __init__(self, source: str, shape: Shape) -> None:
        super().__init__(source, f"spike.synth {shape}", ROLE, "test-a", "2026-12-24")
        self.rng = random.Random(f"exam-{source}-{shape.seed}")  # noqa: S311 (data, not a secret)
        self.used = set[str | int]()

    def one[T: str | int](self, choices: Sequence[T]) -> T:
        """Someone no other question is about."""
        chosen = self.rng.choice([c for c in choices if c not in self.used])
        self.used.add(chosen)
        return chosen

    def coin(self) -> bool:
        return self.rng.random() < 0.5


class _Jobs(Backups):
    """``Backups`` and the periods the questions name."""

    def __init__(self, made: dict[str, Tables], shape: Shape) -> None:
        super().__init__(made, shape)
        self.now = f"It is {at(self.end)}. "
        self.week, self.fortnight = self.end - 7 * DAY, self.end - 14 * DAY
        self.everyone = sorted(self.clients)
        self.healthy = sorted(set(self.everyone) - {int(f["client_id"]) for f in self.faults})

    def full(self, client: int) -> list[Row]:
        return [j for j in self.of(client, "completed") if j["level"] == "full"]

    def read(self, since: int, until: int) -> int:
        return sum(j.get("read_bytes", 0) for j in self.jobs if since <= j["start_utc"] < until)

    def of_plan(self, plan: Row) -> list[int]:
        return [c for c in self.everyone if self.clients[c]["plan_id"] == plan["plan_id"]]

    def trend(self, clients: Sequence[int]) -> str:
        """Failed jobs of the last 14 days against those of the 14 days before."""
        earlier = self.fortnight - 14 * DAY
        return compare(
            len(self.failed(self.fortnight, self.end, clients)),
            len(self.failed(earlier, self.fortnight, clients)),
        )


def backup_questions(made: dict[str, Tables], shape: Shape) -> list[Question]:
    data, new = _Jobs(made, shape), _Set("E-CV", shape)
    # First, for there are few of them.
    open_ = {
        kind: sorted(int(f["client_id"]) for f in data.faults if f["kind"] == kind and f["open"])
        for kind in EVENTS
    }
    blamed = [(new.one(open_[kind]), event) for kind, event in EVENTS.items() for _ in range(2)]
    first, second = new.rng.sample(made["commcell"]["plans"], 2)
    _backup_numbers(new, data, first)
    _backup_values(new, data, made["commcell"]["storage"])
    _backup_trends(new, data, second)
    _backup_tops(new, data, made["commcell"]["plans"])
    _backup_states(new, data)
    for client, event in blamed:
        cause = Cause(entity=data.name(client), event=event, time_utc=data.last_good(client))
        text = f"{data.now}Why does {data.name(client)} have no fresh backup? "
        text += WHY.format(what="client")
        new.add(6, data.name(client), text, cause=cause, seconds=3600)
    for text in (
        "How many files did the last full backup of {} hold?",
        "Which person started the last job of {}?",
        "In which building does {} stand?",
        "How many minutes did the last restore of {} take?",
    ):
        name = data.name(new.one(data.healthy))
        new.add(7, name, text.format(name), cannot=True)
    name = data.name(new.one(data.healthy))
    new.add(8, name, f"Which team owns the client {name}?", cannot=True)
    return new.questions


def _backup_numbers(new: _Set, data: _Jobs, plan: Row) -> None:
    text = f"{data.now}How many jobs of the clients with the plan {plan['name']} failed that "
    text += f"started from {at(data.fortnight)} to now?"
    failed = data.failed(data.fortnight, data.end, data.of_plan(plan))
    new.add(1, plan["name"], text, number=len(failed))
    system = new.rng.choice(sorted({c["os"] for c in data.clients.values()}))
    text = f"How many clients have the operating system {system}?"
    new.add(1, system, text, number=sum(c["os"] == system for c in data.clients.values()))
    read = data.read(data.week, data.end) / GIB
    text = f"{data.now}How many GiB (1024^3 bytes) did the jobs that started from {at(data.week)} "
    new.add(
        1, "read", text + "to now read in total?", number=read, unit="GiB", tolerance=read / 100
    )


def _backup_values(new: _Set, data: _Jobs, storage: Sequence[Row]) -> None:
    row = new.rng.choice(storage)
    used = (row["capacity_bytes"] - row["free_bytes"]) / GIB
    text = f"How many GiB (1024^3 bytes) were used, that is not free, in {row['pool']} "
    text += f"at {at(row['time_utc'])}?"
    new.add(2, "storage", text, number=used, unit="GiB", tolerance=used / 100)
    client = new.one([c for c in data.healthy if data.full(c)])
    job = new.rng.choice(data.full(client))
    size = job["written_bytes"] / GIB
    text = f"How many GiB (1024^3 bytes) did the full backup of {data.name(client)} that started "
    text += f"at {at(job['start_utc'])} write?"
    new.add(2, data.name(client), text, number=size, unit="GiB", tolerance=size / 100)
    status = new.rng.choice(["completed", "failed"])
    client = new.one([c for c in data.healthy if data.of(c, status)])
    job = new.rng.choice(data.of(client, status))
    text = f"How did the job of {data.name(client)} that started at {at(job['start_utc'])} end, "
    new.add(2, data.name(client), text + "completed or failed?", category=status)


def _backup_trends(new: _Set, data: _Jobs, plan: Row) -> None:
    text = f"{data.now}Did all jobs together read more or fewer bytes in the last 7 days than in "
    trend = compare(data.read(data.week, data.end), data.read(data.fortnight, data.week))
    new.add(3, "read", f"{text}the 7 days before? {MORE}", category=trend)
    text = f"{data.now}Did more or fewer jobs of the clients with the plan {plan['name']} fail "
    text += f"in the last 14 days than in the 14 days before? {MORE}"
    new.add(3, plan["name"], text, category=data.trend(data.of_plan(plan)))
    client = new.one([c for c in data.everyone if data.of(c, "failed")])
    text = f"{data.now}Did more or fewer jobs of {data.name(client)} fail in the last 14 days "
    text += f"than in the 14 days before? {MORE}"
    new.add(3, data.name(client), text, category=data.trend([client]))


def _backup_tops(new: _Set, data: _Jobs, plans: Sequence[Row]) -> None:
    volume: Counter[str] = Counter()
    for job in data.jobs:
        if job["start_utc"] >= data.week:
            volume[data.name(job["client_id"])] += job.get("read_bytes", 0)
    text = f"{data.now}Which client read the most bytes in the jobs that started in the last "
    new.add(4, "volume", f"{text}7 days? {CLIENT}", ids=top(volume))
    days = Counter(at(j["start_utc"])[:10] for j in data.failed(0, data.end))
    text = "On which day (UTC, as YYYY-MM-DD) did the most failed jobs start, in all the data? "
    new.add(4, "days", text + "Name all when several share it.", ids=top(days))
    sizes = Counter({p["name"]: len(data.of_plan(p)) for p in plans})
    text = "Which plan do the most clients have? Name all when several share it. "
    new.add(4, "plans", text + NAME.format(id="plan_id"), ids=top(sizes))


def _backup_states(new: _Set, data: _Jobs) -> None:
    recent = {j["client_id"] for j in data.failed(data.fortnight, data.end)}
    failing = new.coin()
    client = new.one([c for c in data.everyone if (c in recent) == failing])
    text = f"{data.now}Did any job of {data.name(client)} that started in the last 14 days fail?"
    new.add(5, data.name(client), text, yes=failing)
    failures = Counter(j["client_id"] for j in data.failed(data.week, data.end))
    text = f"{data.now}Which clients have at least 3 failed jobs that started in the last 7 days? "
    often = sorted(data.name(c) for c, count in failures.items() if count >= 3)
    new.add(5, "streaks", text + CLIENT, ids=often)
    since = data.end - 8 * DAY
    late = [c for c in data.everyone if not any(j["start_utc"] >= since for j in data.full(c))]
    text = f"{data.now}Which clients have had no completed full backup that started in the last "
    new.add(5, "fulls", f"{text}8 days? {CLIENT}", ids=sorted(data.name(c) for c in late))


class _Items(Cmdb):
    def __init__(self, made: dict[str, Tables]) -> None:
        super().__init__(made)
        self.active = sorted(c for c, i in self.items.items() if i["status"] == "active")
        self.found = {x["ci_id"] for x in made["truth"]["links"]}  # by whatever key
        self.os = {c: str(i["os"]) for c, i in self.items.items()}

    def app(self, app: str) -> str:
        return str(self.apps[app]["name"])

    def clients(self, app: str) -> list[int]:
        return [self.client[c] for c in self.members[app] if c in self.client]


def cmdb_questions(made: dict[str, Tables], shape: Shape) -> list[Question]:
    data, cmdb, new = _Jobs(made, shape), _Items(made), _Set("E-CMDB", shape)
    causes = _causes(new, data, cmdb)  # first, for there are few of them
    first, second = new.rng.sample(sorted({cmdb.os[c] for c in cmdb.active}), 2)
    _cmdb_numbers(new, cmdb, first)
    _cmdb_values(new, cmdb)
    _cmdb_trends(new, data, cmdb, second)
    _cmdb_tops(new, data, cmdb)
    _cmdb_states(new, data, cmdb)
    for about, text, cause in causes:
        new.add(6, about, data.now + text, cause=cause, seconds=3600)
    for text in ("How many processor cores does {} have?", "In which rack is {}?"):
        ci = new.one(cmdb.active)
        new.add(7, ci, text.format(ci), cannot=True)
    for text in ("How many people use {}?", "When does the support contract of {} end?"):
        app = new.one(sorted(cmdb.running))
        new.add(7, app, text.format(cmdb.app(app)), cannot=True)
    ci = new.one(cmdb.active)
    new.add(8, ci, f"Which team owns {ci}?", cannot=True)
    return new.questions


def _cmdb_numbers(new: _Set, cmdb: _Items, system: str) -> None:
    exempt = sum(not cmdb.items[c]["backup_required"] for c in cmdb.active)
    text = "How many active servers (CI) in the CMDB do not have to be backed up?"
    new.add(1, "items", text, number=exempt)
    text = "How many retired applications does the CMDB have?"
    new.add(1, "applications", text, number=len(cmdb.apps) - len(cmdb.running))
    text = f"How many active servers in the CMDB have the operating system {system}?"
    new.add(1, system, text, number=sum(cmdb.os[c] == system for c in cmdb.active))


def _cmdb_values(new: _Set, cmdb: _Items) -> None:
    question = "What is the status of {} in the CMDB, active or retired?"
    status = new.rng.choice(["active", "retired"])
    named = sorted(c for c, i in cmdb.items.items() if i["status"] == status and "fqdn" in i)
    ci = new.one(named)
    new.add(2, ci, question.format(cmdb.items[ci]["fqdn"]), category=status)
    ci = new.one(cmdb.active)
    text = f"Which operating system does the CMDB have for {ci}? {options(cmdb.os.values())}"
    new.add(2, ci, text, category=cmdb.os[ci])
    status = new.rng.choice(["active", "retired"])
    app = new.one(sorted(a for a, row in cmdb.apps.items() if row["status"] == status))
    new.add(2, app, question.format(cmdb.app(app)), category=status)


def _cmdb_trends(new: _Set, data: _Jobs, cmdb: _Items, system: str) -> None:
    span = f"in the last 14 days than in the 14 days before? {MORE} {LINKED}"
    for app, answer in _compared(new, data, cmdb):
        text = f"{data.now}Did more or fewer backup jobs of the servers of {cmdb.app(app)} fail "
        new.add(3, app, text + span, category=answer)
    ids = [client for ci, client in cmdb.client.items() if cmdb.os[ci] == system]
    text = f"{data.now}Take the servers for which the CMDB has the operating system {system}. "
    text += "Did more or fewer of their backup jobs fail "
    new.add(3, system, text + span, category=data.trend(ids))


def _cmdb_tops(new: _Set, data: _Jobs, cmdb: _Items) -> None:
    needs = Counter(c for a in cmdb.running for c in cmdb.members[a])
    text = "Which server (ci_id) do the most active applications need? Name all when several "
    new.add(4, "members", text + "share it.", ids=top(needs))
    failures = Counter(
        {cmdb.app(a): len(data.failed(0, data.end, cmdb.clients(a))) for a in cmdb.running}
    )
    text = "The servers of which active application have the most failed backup jobs together, in "
    text += f"all the data? Name all applications when several share it. {LINKED} "
    new.add(4, "failures", text + NAME.format(id="app_id"), ids=top(failures))
    retired = Counter(cmdb.os[c] for c, i in cmdb.items.items() if i["status"] == "retired")
    text = "Which operating system do most retired servers in the CMDB have? Name all when "
    new.add(4, "retired", text + "several share it.", ids=top(retired))


def _cmdb_states(new: _Set, data: _Jobs, cmdb: _Items) -> None:
    active = set(cmdb.active)
    gone = [a for a in cmdb.running if not active.issuperset(cmdb.members[a])]
    text = "Which active applications still need a retired server? "
    new.add(5, "retired", text + NAME.format(id="app_id"), ids=sorted(cmdb.app(a) for a in gone))
    state = new.rng.choice(["valid", "invalid"])
    app = new.one(sorted(a for a in cmdb.running if cmdb.state[a] == state))
    text = f"{data.now}Does {cmdb.app(app)} have a valid backup? {VALID}"
    new.add(5, app, text, yes=state == "valid")
    alone = [c for c in cmdb.active if cmdb.items[c]["backup_required"] and c not in cmdb.found]
    text = "Which active servers (ci_id) that have to be backed up are no client of the backup "
    text += "server, neither by their full name, nor by their short name, nor by their address?"
    new.add(5, "unprotected", text, ids=alone)


def _compared(new: _Set, data: _Jobs, cmdb: _Items) -> list[tuple[str, str]]:
    """Two applications, with different answers when there are such."""
    sure = [a for a in sorted(cmdb.running) if all(c in cmdb.client for c in cmdb.members[a])]
    new.rng.shuffle(sure)
    by_answer: dict[str, list[str]] = {}
    for app in sure:
        by_answer.setdefault(data.trend(cmdb.clients(app)), []).append(app)
    firsts = [(apps.pop(0), answer) for answer, apps in by_answer.items()]
    chosen = [*firsts, *((a, answer) for answer, apps in by_answer.items() for a in apps)][:2]
    new.used.update(app for app, _ in chosen)
    return chosen


def _causes(new: _Set, data: _Jobs, cmdb: _Items) -> list[tuple[str, str, Cause]]:
    """Two applications with one server to blame, and servers; each time another server."""
    events = {int(f["client_id"]): EVENTS.get(f["kind"]) for f in data.faults if f["open"]}
    needed = [c for c in cmdb.active if cmdb.items[c]["backup_required"]]
    blamable = {
        c: Cause(entity=c, event=event, time_utc=data.last_good(cmdb.client[c]))
        for c in needed
        if (event := events.get(cmdb.client.get(c, 0))) and not data.fresh(cmdb.client[c])
    }
    apps = sorted(cmdb.running)
    new.rng.shuffle(apps)
    found: list[tuple[str, str, Cause]] = []
    for app in apps:
        members = [c for c in cmdb.members[app] if c in needed]
        bad = [c for c in members if c not in cmdb.client or not data.fresh(cmdb.client[c])]
        sure = all(c in cmdb.client for c in members)
        if sure and len(bad) == 1 and bad[0] in blamable and bad[0] not in new.used:
            new.used.update((bad[0], app))
            text = f"Why does {cmdb.app(app)} have no valid backup? {VALID} "
            text += WHY.format(what="server (ci_id)")
            found.append((app, text, blamable[bad[0]]))
        if len(found) == 2:
            break
    while len(found) < AUTHOR[6]:
        # The event that was asked for less often, so that no answer is always right.
        asked = Counter(cause.event for *_, cause in found)
        rest = sorted(set(blamable) - new.used)
        fewest = min(asked[blamable[c].event] for c in rest)
        ci = new.one([c for c in rest if asked[blamable[c].event] == fewest])
        text = f"Why does the server {ci} have no fresh backup? {LINKED} "
        found.append((ci, text + WHY.format(what="server (ci_id)"), blamable[ci]))
    return found


AUTHORS: dict[str, Callable[[dict[str, Tables], Shape], list[Question]]] = {
    "E-CV": backup_questions,
    "E-CMDB": cmdb_questions,
}


def wrong_part(questions: Sequence[Question], share: dict[int, int]) -> list[str]:
    """What keeps one part from fitting to the other one."""
    counted = [q for q in questions if q.type in COUNTED]
    types, clusters = Counter(q.type for q in counted), Counter(q.cluster for q in counted)
    wrong = [f"type {t}: {types[t]}, not {n}" for t, n in share.items() if types[t] != n]
    return wrong + [
        f"{c}: {n} questions, at most {PER_CLUSTER} in a part"
        for c, n in clusters.items()
        if n > PER_CLUSTER
    ]


def assemble(
    own: Sequence[Question], independent: Sequence[Question], criteria: Criteria
) -> list[Question]:
    """The whole test set of one source, or ``ValueError`` with everything that is wrong."""
    parts = (("author", own, AUTHOR, "test-a"), ("independent", independent, INDEPENDENT, "test-b"))
    wrong = [f"{name}: {w}" for name, qs, share, _ in parts for w in wrong_part(qs, share)]
    # A result is reported by part, and the id is what says which one a question is of.
    wrong += [
        f"{name}: the id {q.id} is not {q.source}-{mark}-{q.type}-<number>"
        for name, questions, _, mark in parts
        for q in questions
        if not re.fullmatch(rf"{re.escape(q.source)}-{mark}-{q.type}-[1-9]\d*", q.id, re.ASCII)
    ]
    whole = list(chain(own, independent))
    texts = Counter(" ".join(q.text.casefold().split()) for q in whole)
    wrong += [f"asked {n} times: {text}" for text, n in texts.items() if n > 1]
    if wrong := wrong + check_set(whole, criteria, test=True):
        raise ValueError("; ".join(wrong))
    return whole
