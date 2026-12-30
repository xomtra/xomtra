"""The test run of E-HA: a copy of real data, asked on the computer of its owner (ADR 138).

    python -m spike.evaluation.real_run snapshot --out FILE
    python -m spike.evaluation.real_run seal --questions FILE --snapshot FILE --salt FILE
    python -m spike.evaluation.real_run run --questions FILE --snapshot FILE --salt FILE \\
        --consent FILE --key FILE --folder FOLDER --seed 1

The owner writes the questions from what they know and checks each answer in Home Assistant, never
with a query an AI wrote (part B). No file of a run may lie in a git repository, and no public CI
runs it (part D). ``seal`` checks the set, makes the salt and shows the fingerprints to publish.
``run`` only shows its plan until ``--pay`` is added; without the consent of the owner for this
source it does not even do that.

The copy is a file that only this reads: nothing in it changes during a run.
"""

import argparse
import asyncio
import json
import os
import secrets
import sys
from collections.abc import Sequence
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, NoReturn

import duckdb

from hacore.lake import LakeSettings, connect, sql_literal
from hacore.secretstore import load_env
from spike.evaluation.anthropic_api import Haiku, read_key
from spike.evaluation.budget import BudgetExceeded, Ledger
from spike.evaluation.criteria import Criteria, load
from spike.evaluation.harness import RunInvalid, branches
from spike.evaluation.home import scratch
from spike.evaluation.measure import PUBLISHED, Nobody, silenced
from spike.evaluation.pilot import as_ctrl_c, commit, new, outside
from spike.evaluation.questions import check_set
from spike.evaluation.real import (
    SOURCE,
    Real,
    digest,
    not_in_a_ci,
    numbered,
    opened,
    private,
    read_consent,
    read_questions,
    sealed,
    unseen,
)
from spike.evaluation.runner import Answer, Setup, check, dumps, run
from spike.evaluation.trial import public
from xomtra_mcp.data import VIEWS

# What the server reads, and nothing else of the lake.
TABLES = sorted({view.source for view in VIEWS.values()} | {"catalog.analysis_run"})
SALT_BYTES = 32


def snapshot(out: Path) -> None:
    """Copies what the views read. The lake is opened only to read, with the settings of the
    instance in the environment."""
    target = outside(out)
    if target.exists():
        raise RunInvalid("the file for the copy is there already")
    load_env()  # of the service in whose container it runs
    try:
        settings = LakeSettings.from_env()
    except ValueError as error:
        known = str(error).startswith("Missing environment variables: ")  # their names alone
        text = str(error) if known else "a setting of the lake has a wrong value"
        raise RunInvalid(text) from None
    before = os.umask(0o077)  # DuckDB makes the file, for its owner alone
    try:
        with scratch() as folder:
            # DuckDB would put what does not fit into the memory into the current folder.
            spill = str(outside(Path(settings.temp_directory or folder)))
            with connect(replace(settings, temp_directory=spill), read_only=True) as con:
                copy(con, target)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    finally:
        os.umask(before)


def copy(con: duckdb.DuckDBPyConnection, target: Path) -> None:
    """What every branch hides stays out, since no answer could use it: the entities, also in
    lists, and the values of the columns."""
    grants = branches().values()
    hidden = frozenset.intersection(*(grant.hide_columns for grant in grants))
    denied = sorted(frozenset.intersection(*(grant.deny_entities for grant in grants)))
    if not denied:
        raise RunInvalid("the branches hide no entity in common: check their roles")
    others = " AND ".join(f"coalesce(NOT {{0}} GLOB {sql_literal(p)}, TRUE)" for p in denied)
    kept: dict[str, list[str]] = {table: ["TRUE"] for table in TABLES}
    changed: dict[str, list[str]] = {table: [] for table in TABLES}
    changed["catalog.analysis_run"].append("NULL AS ungrouped")  # entities; not read
    for view in VIEWS.values():
        kept[view.source] += [others.format(column) for column in view.entity_columns]
        changed[view.source] += [
            f"list_filter({column}, lambda x: {others.format('x')}) AS {column}"
            for column in view.entity_lists
        ]
    for name, column in sorted(hidden):
        changed[VIEWS[name].source].append(f"NULL AS {column}")
    con.execute(f"ATTACH {sql_literal(str(target))} AS copy")
    con.execute("BEGIN")  # one state of the lake, also when a nightly job runs
    for schema in sorted({table.partition(".")[0] for table in TABLES}):
        con.execute(f"CREATE SCHEMA copy.{schema}")
    for table in TABLES:
        columns = f"* REPLACE ({', '.join(changed[table])})" if changed[table] else "*"
        con.execute(
            f"CREATE TABLE copy.{table} AS SELECT {columns} FROM lake.{table} "  # noqa: S608 (fixed)
            f"WHERE {' AND '.join(kept[table])}"
        )
    con.execute("COMMIT")
    con.execute("DETACH copy")


def seal(given: argparse.Namespace, criteria: Criteria) -> None:
    """Once for the set, before the first run."""
    found = read_questions(outside(given.questions))
    wrong = check_set(numbered(found), criteria, test=True)
    if {q.source for q in found} != {SOURCE}:
        wrong.append("the set is of another source")
    snapshot = outside(given.snapshot)
    with opened(snapshot) as con:
        wrong += [
            f"{name}: its answer names what the branches do not see"
            for name in unseen(numbered(found), con)
        ]
        copied = digest(snapshot)
    if wrong:
        raise RunInvalid("; ".join(wrong))
    salt = secrets.token_bytes(SALT_BYTES)
    shown = sealed(found, salt, copied)
    with new(outside(given.salt)) as write:
        write(salt.hex())
    print(json.dumps({SOURCE: shown}, indent=2))


async def measure(given: argparse.Namespace, criteria: Criteria) -> dict[str, Any] | str:
    try:
        salt = bytes.fromhex(private(outside(given.salt)).decode("ascii").strip())
        published = json.loads(PUBLISHED.read_text("utf-8"))
    except ValueError:
        raise RunInvalid("the salt or the published fingerprints cannot be read") from None
    real = Real(
        outside(given.questions),
        outside(given.snapshot),
        salt,
        published,
        read_consent(outside(given.consent)),
    )
    price, times = criteria.repetitions.price_per_answer_usd, criteria.repetitions.chosen
    if price is None or times is None:
        raise RunInvalid("a test run needs frozen criteria")
    setup = Setup(
        SOURCE, sorted(criteria.sets[SOURCE].branches), commit(), given.seed, times, real=real
    )
    folder, key = outside(given.folder), outside(given.key)
    known = check(setup, Nobody(), criteria)  # also with --pay: a refusal leaves no folder
    with opened(real.snapshot):
        planned = len(known.questions) * len(setup.branches) * times
    if not given.pay:
        return f"{planned} answers, expected {planned * price:.3f} USD; nothing was sent"
    async with Haiku(read_key(key)) as model:
        folder.mkdir(mode=0o700)  # a new one: no run writes over another
        ledger = Ledger.create(folder / "ledger", criteria.budget_usd)
        with (
            silenced(folder),
            new(folder / "answers.jsonl") as line,
            new(folder / "record.json") as whole,
        ):

            def keep(answer: Answer) -> None:
                line(dumps(asdict(answer), indent=None) + "\n")

            record = await run(setup, model, criteria, ledger, price, keep)
            record["consent"] = real.consent.model_dump(mode="json")
            whole(dumps(record))
    return public(record)


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        """Without the words it refuses: they may be a path, or a part of one."""
        if not message.startswith("the following arguments are required: "):
            message = "wrong options, or a path with a space and no quotes"
        self.exit(2, f"refused: {message}; see --help\n")


def parser() -> argparse.ArgumentParser:
    top = Parser(description="The test run of E-HA", allow_abbrev=False)
    commands = top.add_subparsers(dest="command", required=True)
    one = commands.add_parser("snapshot", help="the copy of the lake", allow_abbrev=False)
    one.add_argument("--out", type=Path, required=True, help="a new file")
    files = argparse.ArgumentParser(add_help=False)
    files.add_argument("--questions", type=Path, required=True, help="a JSON list")
    files.add_argument("--snapshot", type=Path, required=True)
    files.add_argument("--salt", type=Path, required=True, help="a new file for seal")
    whole: dict[str, Any] = {"parents": [files], "allow_abbrev": False}
    commands.add_parser("seal", help="checks the set and shows what to publish", **whole)
    asked = commands.add_parser("run", help="a dry one without --pay", **whole)
    asked.add_argument("--consent", type=Path, required=True)
    asked.add_argument("--key", type=Path, required=True, help="a file with the mode 0600")
    asked.add_argument("--folder", type=Path, required=True, help="a new one for the record")
    asked.add_argument("--seed", type=int, required=True, help="of the order alone")
    asked.add_argument("--pay", action="store_true", help="really ask the paid API")
    return top


def option(given: argparse.Namespace, error: OSError) -> str:
    """The option whose file it is about, instead of the path."""
    paths = {name: value for name, value in vars(given).items() if isinstance(value, Path)}
    about = [
        name for name, path in paths.items() if str(path.expanduser().resolve()) == error.filename
    ]
    return f" (--{about[0]})" if about else ""


def main(words: Sequence[str] | None = None) -> int:
    words = sys.argv[1:] if words is None else words
    if any("sk-ant-" in word for word in words):  # before anything repeats it
        print("refused: a key is no argument. Revoke it: the shell keeps it", file=sys.stderr)
        return 2
    given = parser().parse_args(words)
    as_ctrl_c()
    criteria = load()
    shown: dict[str, Any] | str = ""
    try:
        not_in_a_ci()
        if given.command == "snapshot":
            snapshot(given.out)
        elif given.command == "seal":
            seal(given, criteria)
        else:
            shown = asyncio.run(measure(given, criteria))
    except KeyboardInterrupt:
        print("stopped; the paid answers are in answers.jsonl", file=sys.stderr)
        return 130
    except (RunInvalid, BudgetExceeded) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2
    except OSError as error:  # its text names a file, and with it a person or a computer
        print(f"refused: {type(error).__name__}{option(given, error)}", file=sys.stderr)
        return 2
    except Exception as error:  # one of DuckDB repeats a value or a password
        print(f"failed: {type(error).__name__}", file=sys.stderr)
        return 2
    print(shown if isinstance(shown, str) else json.dumps(shown, indent=2))
    return 0 if isinstance(shown, str) or shown["valid"] else 1


if __name__ == "__main__":
    sys.exit(main())
