"""The ledger in a branch, against a real git repository on the disk."""

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from spike.evaluation import repo_ledger
from spike.evaluation.budget import NANO
from spike.evaluation.criteria import load
from spike.evaluation.repo_ledger import (
    FILE,
    REF,
    Changed,
    LedgerError,
    Repository,
    main,
    repository,
    reservation,
)

BUDGET = load().budget_usd
HARNESS = "a" * 40
CENT = NANO // 100


@pytest.fixture(autouse=True)
def identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.org")


@pytest.fixture
def remote(tmp_path: Path) -> str:
    folder = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(folder)], check=True)  # noqa: S603, S607
    return str(folder)


@pytest.fixture
def root(remote: str) -> str:
    with repository(remote) as ledger:
        return ledger.open(0)


def git(remote: str, *words: str, given: bytes = b"") -> str:
    done = subprocess.run(  # noqa: S603
        ["git", *words],  # noqa: S607
        cwd=remote,
        input=given,
        capture_output=True,
        check=True,
    )
    return done.stdout.decode().strip()


def line(**record: Any) -> bytes:
    return json.dumps(record, sort_keys=True).encode() + b"\n"


def reserved(run: str, cents: int = 10, purpose: str = "pilot") -> bytes:
    return line(kind="reserve", run=run, purpose=purpose, commit=HARNESS, nano_usd=cents * CENT)


def text_of(remote: str, commit: str = REF) -> bytes:
    return git(remote, "show", f"{commit}:{FILE}").encode() + b"\n"


def forge(remote: str, text: bytes, *parents: str, name: str = FILE, mode: str = "100644") -> str:
    """A commit as someone with the right to push could make it, past our code."""
    blob = git(remote, "hash-object", "-w", "--stdin", given=text)
    tree = git(remote, "mktree", given=f"{mode} blob {blob}\t{name}\n".encode())
    before = [word for parent in parents for word in ("-p", parent)]
    commit = git(remote, "commit-tree", tree, *before, "-m", "forged")
    git(remote, "update-ref", REF, commit)
    return commit


def tip(remote: str) -> str:
    return git(remote, "rev-parse", REF)


def book(remote: str, root: str, run: str, cents: int = 10, **more: Any) -> repo_ledger.State:
    purpose = more.pop("purpose", "pilot")
    with repository(remote) as ledger:
        make = reservation(run, purpose, HARNESS, cents * CENT, BUDGET, **more)
        return ledger.append(root, make)


def close(remote: str, root: str, run: str, cents: int, kind: str = "close") -> repo_ledger.State:
    record = {"kind": kind, "run": run, "nano_usd": cents * CENT}
    with repository(remote) as ledger:
        return ledger.append(root, lambda _: record)


def read(remote: str, root: str) -> repo_ledger.State:
    with repository(remote) as ledger:
        return ledger.read(root)[0]


def test_a_run_from_its_reservation_to_its_price(remote: str, root: str) -> None:
    state = book(remote, root, "gh-1", 40)
    assert state.tip == tip(remote) != root
    assert state.allows("gh-1", state.tip).highest == 40 * CENT
    assert state.spent() == state.spent("pilot") == 40 * CENT
    after = close(remote, root, "gh-1", 7)
    assert after.spent() == 7 * CENT
    assert after.left("pilot", BUDGET) == 93 * CENT
    with pytest.raises(LedgerError, match="no open reservation"):
        after.allows("gh-1")
    assert git(remote, "rev-list", "--count", REF) == "3"
    assert text_of(remote).count(b"\n") == 3


def test_a_run_that_never_ended_costs_its_highest_price(remote: str, root: str) -> None:
    book(remote, root, "gh-1", 60)
    with pytest.raises(LedgerError, match=r"0\.500000 USD is more than the 0\.400000 left"):
        book(remote, root, "gh-2", 50)
    assert close(remote, root, "gh-1", 0, "release").left("pilot", BUDGET) == NANO


def test_every_purpose_has_its_own_limit(remote: str, root: str) -> None:
    book(remote, root, "gh-1", 175, purpose="synthetic")
    book(remote, root, "ha-1", 175, purpose="home")
    state = book(remote, root, "gh-2", 100)
    assert [state.left(p, BUDGET) for p in repo_ledger.PURPOSES] == [0, 0, 0]
    for purpose in repo_ledger.PURPOSES:
        with pytest.raises(LedgerError, match="is more than"):
            book(remote, root, "gh-3", 1, purpose=purpose)


@pytest.mark.parametrize(("purpose", "cents"), [("pilot", 100), ("synthetic", 175), ("home", 175)])
def test_the_first_run_keeps_the_limit(remote: str, root: str, purpose: str, cents: int) -> None:
    with pytest.raises(LedgerError, match="is more than"):
        book(remote, root, "gh-1", cents + 1, purpose=purpose)
    assert book(remote, root, "gh-1", cents, purpose=purpose).left(purpose, BUDGET) == 0


def test_what_was_spent_before_counts(remote: str) -> None:
    with repository(remote) as ledger:
        root = ledger.open(4 * NANO)
    assert read(remote, root).left("synthetic", BUDGET) == NANO // 2
    with pytest.raises(LedgerError, match="is more than"):
        book(remote, root, "gh-1", 51)


def test_there_is_no_ledger(remote: str) -> None:
    with pytest.raises(LedgerError, match="git fetch"):
        read(remote, "b" * 40)
    with pytest.raises(LedgerError, match="git fetch"):
        book(remote, "b" * 40, "gh-1")
    assert git(remote, "for-each-ref") == ""


@pytest.mark.parametrize("named", ["", "HEAD", "b" * 39, "B" * 40, "b" * 41])
def test_the_first_commit_has_to_be_named(remote: str, root: str, named: str) -> None:
    with pytest.raises(LedgerError, match="is not named"):
        read(remote, named)


def test_it_is_opened_once(remote: str, root: str) -> None:
    with repository(remote) as ledger, pytest.raises(LedgerError, match="git push"):
        ledger.open(1)
    assert tip(remote) == root


def test_another_ledger_in_its_place(remote: str, root: str) -> None:
    book(remote, root, "gh-1")
    forge(remote, line(kind="opened", version=1, nano_usd=1))
    with pytest.raises(LedgerError, match="begins with another commit"):
        read(remote, root)


def test_a_history_that_was_written_again(remote: str, root: str) -> None:
    book(remote, root, "gh-1", 90)
    first = text_of(remote, root)
    again = forge(remote, first)  # the same text, another commit
    forge(remote, first + reserved("gh-1", 1), again)
    with pytest.raises(LedgerError, match="begins with another commit"):
        read(remote, root)


@pytest.mark.parametrize(
    "change",
    [
        lambda text: text,
        lambda text: text[: text.rindex(b"\n", 0, -1) + 1],
        lambda text: text.replace(b"100000000", b"000000001"),
        lambda text: text.replace(b"100000000", b"900000000") + reserved("gh-2"),
        lambda text: text + reserved("gh-2") + reserved("gh-3"),
        lambda text: reserved("gh-2") + text,
        lambda text: text + reserved("gh-2")[:-1],
        lambda text: text + b"\n",
        lambda _: b"",
    ],
    ids=["none", "removed", "changed", "changed and one", "two", "before", "half", "empty", "gone"],
)
def test_a_commit_that_does_not_add_one_record(
    remote: str, root: str, change: Callable[[bytes], bytes]
) -> None:
    before = book(remote, root, "gh-1").tip
    forge(remote, change(text_of(remote)), before)
    with pytest.raises(LedgerError, match="does not add one record"):
        read(remote, root)


def test_a_change_that_a_later_commit_takes_back(remote: str, root: str) -> None:
    before = book(remote, root, "gh-1").tip
    text = text_of(remote)
    middle = forge(remote, text_of(remote, root), before)
    forge(remote, text, middle)
    with pytest.raises(LedgerError, match="does not add one record"):
        read(remote, root)


def test_a_merge_is_no_record(remote: str, root: str) -> None:
    one = forge(remote, text_of(remote, root) + reserved("gh-1"), root)
    two = forge(remote, text_of(remote, root) + reserved("gh-2"), root)
    forge(remote, text_of(remote, one) + reserved("gh-2"), one, two)
    with pytest.raises(LedgerError, match="does not follow"):
        read(remote, root)


@pytest.mark.parametrize(
    "record",
    [
        reserved("gh-1"),
        reserved("gh-2", 0),
        reserved("gh-2", -5),
        reserved("GH 2"),
        reserved("gh-2", purpose="other"),
        reserved("gh-2").replace(HARNESS.encode(), b"main"),
        reserved("gh-2").replace(b"100000000", b"1e8"),
        reserved("gh-2").replace(b"100000000", b"true"),
        reserved("gh-2").replace(b'"run"', b'"nano_usd": 1, "run"'),
        line(kind="reserve", run="gh-2", purpose="pilot", commit=HARNESS, nano_usd=1, note="x"),
        line(kind="close", run="gh-2", nano_usd=0),
        line(kind="close", run="gh-1", nano_usd=11 * CENT),
        line(kind="close", run="gh-1", nano_usd=-1),
        line(kind="close", run=1, nano_usd=1),
        line(kind="opened", version=1, nano_usd=0),
        line(kind="other", run="gh-1", nano_usd=0),
        line(nano_usd=0),
        b"[]\n",
        b"\xff\n",
        b"null\n",
    ],
)
def test_a_record_that_cannot_be(remote: str, root: str, record: bytes) -> None:
    before = book(remote, root, "gh-1").tip
    forge(remote, text_of(remote) + record, before)
    with pytest.raises(LedgerError):
        read(remote, root)
    with pytest.raises(LedgerError):
        book(remote, root, "gh-9", 1)


def test_a_run_is_closed_once(remote: str, root: str) -> None:
    book(remote, root, "gh-1")
    close(remote, root, "gh-1", 1)
    for kind in ("close", "release"):
        with pytest.raises(LedgerError, match="no open reservation"):
            close(remote, root, "gh-1", 0, kind)
    with pytest.raises(LedgerError, match="a second"):
        book(remote, root, "gh-1")
    assert git(remote, "rev-list", "--count", REF) == "3"


@pytest.mark.parametrize(
    "first",
    [
        line(kind="opened", version=2, nano_usd=0),
        line(kind="opened", version=True, nano_usd=0),
        line(kind="opened", nano_usd=0),
        reserved("gh-1"),
    ],
)
def test_a_first_record_that_opens_nothing(remote: str, first: bytes) -> None:
    root = forge(remote, first)
    with pytest.raises(LedgerError):
        read(remote, root)


@pytest.mark.parametrize("more", [{"name": "other"}, {"mode": "120000"}, {"mode": "100755"}])
def test_a_commit_with_another_file(remote: str, root: str, more: dict[str, str]) -> None:
    forge(remote, text_of(remote) + reserved("gh-1"), root, **more)
    with pytest.raises(LedgerError, match="something else than the ledger"):
        read(remote, root)


def test_a_second_file_beside_the_ledger(remote: str, root: str) -> None:
    text = text_of(remote) + reserved("gh-1")
    blob = git(remote, "hash-object", "-w", "--stdin", given=text)
    both = "".join(f"100644 blob {blob}\t{name}\n" for name in (FILE, "other"))
    tree = git(remote, "mktree", given=both.encode())
    commit = git(remote, "commit-tree", tree, "-p", root, "-m", "forged")
    git(remote, "update-ref", REF, commit)
    with pytest.raises(LedgerError, match="something else than the ledger"):
        read(remote, root)


def test_an_end_that_was_cut_off(remote: str, root: str) -> None:
    """The branch alone looks whole. The runs that GitHub knows say that it is not."""
    book(remote, root, "gh-1")
    git(remote, "update-ref", REF, root)
    assert read(remote, root).runs == {}
    with pytest.raises(LedgerError, match=r"not in the ledger: \['gh-1'\]"):
        book(remote, root, "gh-2", reached=["gh-1"])
    assert tip(remote) == root


def test_a_false_price_after_the_check(remote: str, root: str) -> None:
    """Between the reservation, which the maintainer compared, and the job with the key."""
    booked = book(remote, root, "gh-1").tip
    forge(remote, text_of(remote) + line(kind="close", run="gh-1", nano_usd=0), booked)
    with pytest.raises(Changed):
        read(remote, root).allows("gh-1", booked)


def test_any_record_after_the_reservation_stops_the_run(remote: str, root: str) -> None:
    booked = book(remote, root, "gh-1").tip
    state = book(remote, root, "ha-1", purpose="home")
    with pytest.raises(Changed):
        state.allows("gh-1", booked)
    assert state.allows("ha-1").purpose == "home"
    with pytest.raises(LedgerError, match="no open reservation"):
        state.allows("ha-2")


def meanwhile(monkeypatch: pytest.MonkeyPatch, *acts: Callable[[], object]) -> list[str]:
    """Each act happens once, between a check and the push that follows from it."""
    real, left, seen = Repository._push, list(acts), list[str]()

    def push(self: Repository, commit: str, expected: str) -> None:
        seen.append(expected)
        if left:
            act = left.pop(0)
            monkeypatch.setattr(Repository, "_push", real)
            act()
            monkeypatch.setattr(Repository, "_push", push)
        real(self, commit, expected)

    monkeypatch.setattr(Repository, "_push", push)
    return seen


def test_two_reservations_at_once(remote: str, root: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The later one is counted again on top of the first: both fit."""
    seen = meanwhile(monkeypatch, lambda: book(remote, root, "ha-1", 60))
    state = book(remote, root, "gh-1", 40)
    assert list(state.runs) == ["ha-1", "gh-1"]
    assert seen[0] == root != seen[1]
    assert state.left("pilot", BUDGET) == 0


def test_two_reservations_at_once_that_do_not_fit(
    remote: str, root: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    meanwhile(monkeypatch, lambda: book(remote, root, "ha-1", 61))
    with pytest.raises(LedgerError, match="is more than"):
        book(remote, root, "gh-1", 40)
    assert list(read(remote, root).runs) == ["ha-1"]


def test_a_ledger_that_never_rests(remote: str, root: str, monkeypatch: pytest.MonkeyPatch) -> None:
    acts = [lambda n=n: book(remote, root, f"ha-{n}", 1) for n in range(repo_ledger.TRIES)]
    meanwhile(monkeypatch, *acts)
    with pytest.raises(Changed, match="others keep writing"):
        book(remote, root, "gh-1", 1)
    assert "gh-1" not in read(remote, root).runs


def test_a_branch_that_went_back_is_not_mended(
    remote: str, root: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain push would put the lost records back as if nothing had happened."""
    book(remote, root, "gh-1")
    meanwhile(monkeypatch, lambda: git(remote, "update-ref", REF, root))
    with pytest.raises(LedgerError, match="not in the ledger"):
        book(remote, root, "gh-2", reached=["gh-1"])
    assert tip(remote) == root


def test_an_answer_that_was_lost(remote: str, root: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The push arrived, only its answer did not: nothing is written twice."""
    real = Repository._push

    def push(self: Repository, commit: str, expected: str) -> None:
        real(self, commit, expected)
        raise LedgerError("git push: connection lost")

    monkeypatch.setattr(Repository, "_push", push)
    assert list(book(remote, root, "gh-1").runs) == ["gh-1"]
    assert git(remote, "rev-list", "--count", REF) == "2"


def test_without_the_right_to_write(remote: str, root: str) -> None:
    hook = Path(remote, "hooks/pre-receive")
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho no right >&2\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(LedgerError, match="no right"):
        book(remote, root, "gh-1")


@pytest.mark.parametrize("address", ["--upload-pack=x", "https://user:word@example.org/x"])
def test_an_address_that_is_more_than_one(address: str) -> None:
    with pytest.raises(LedgerError, match="option or a password") as refused, repository(address):
        pass
    assert "word@" not in str(refused.value)


def test_the_repository_around_it_is_not_touched(
    remote: str, root: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a hook git names the repository it runs in."""
    other = tmp_path / "other"
    subprocess.run(["git", "init", "--quiet", str(other)], check=True)  # noqa: S603, S607
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    assert read(remote, root).spent() == 0
    monkeypatch.delenv("GIT_DIR")
    assert git(str(other), "for-each-ref") == ""


# The command


def command(remote: str, *words: str) -> int:
    return main(["--remote", remote, *words])


def test_the_command(remote: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert command(remote, "open", "--usd", "0.25") == 0
    root = capsys.readouterr().out.split()[1]
    whole = ["--root", root, "--run", "gh-1"]
    booking = [*whole, "--usd", "0.4", "--purpose", "pilot", "--commit", HARNESS]
    assert command(remote, "reserve", *booking) == 0
    said = capsys.readouterr().out
    booked = tip(remote)
    assert f"tip {booked}\nspent 0.650000 USD" in said
    assert "open gh-1: 0.400000 USD for pilot" in said
    assert "left for pilot: 0.600000 USD" in said
    assert command(remote, "check", *whole, "--tip", booked) == 0
    assert command(remote, "check", *whole) == 0
    assert command(remote, "check", *whole, "--tip", root) == 1
    assert command(remote, "check", "--root", root, "--run", "gh-2") == 1
    assert command(remote, "close", *whole, "--usd", "0.123456789") == 0
    assert command(remote, "check", *whole) == 1
    capsys.readouterr()
    assert command(remote, "status", "--root", root) == 0
    assert "spent 0.373457 USD" in capsys.readouterr().out
    assert command(remote, "status", "--root", root, "--reached", "gh-7") == 1
    assert "refused: " in capsys.readouterr().err


@pytest.mark.parametrize("amount", ["-1", "nan", "inf", "one", "0.0000000001", ""])
def test_an_amount_that_is_none(remote: str, amount: str) -> None:
    with pytest.raises(SystemExit):
        command(remote, "open", f"--usd={amount}")
    assert git(remote, "for-each-ref") == ""


def test_nothing_is_left_on_the_disk(
    remote: str, root: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "temporary"
    folder.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(folder))
    book(remote, root, "gh-1")
    with pytest.raises(LedgerError):
        book(remote, root, "gh-1")
    assert os.listdir(folder) == []
