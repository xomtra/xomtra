"""The scan for internal data (ADR 139, H5) over real git repositories, no network."""

import importlib.util
import json
import os
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "leak_scan.py"
spec = importlib.util.spec_from_file_location("leak_scan_unit", SCRIPT)
assert spec
assert spec.loader
leak_scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(leak_scan)
SECRET = "backup-host.example.test"  # stands for a name of the maintainer's list
# Built at run time, so this file passes the scan it tests.
PRIVATE = ".".join(["10", "77", "3", "9"])
LOCAL = "nas01" + ".lan"


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.git("init", "-q", "-b", "main")
        self.base = self.commit({"README.md": "start\n"})

    def git(self, *args: str) -> str:
        who = ["-c", "user.name=T", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false"]
        command = ["git", *who, *args]
        return subprocess.run(  # noqa: S603
            command, cwd=self.path, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, files: dict[str, str | None], message: str = "change") -> str:
        for name, text in files.items():
            file = self.path / name
            if text is None:
                file.unlink()
            else:
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def scan(
        self, *args: str, denied: str | None = SECRET, stdin: str = "", **env: str
    ) -> tuple[int, str]:
        full = {k: v for k, v in os.environ.items() if not k.startswith("XOMTRA_LEAK")} | env
        if denied is not None:
            full["XOMTRA_LEAK_DENYLIST"] = denied
        run = subprocess.run(  # noqa: S603
            [sys.executable, "-I", SCRIPT, *(args or ("--range", f"{self.base}..HEAD"))],
            cwd=self.path, env=full, input=stdin, capture_output=True, text=True, check=False,
        )  # fmt: skip
        return run.returncode, run.stdout + run.stderr


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    path = tmp_path / "repo"
    path.mkdir()
    return Repo(path)


def test_a_clean_change_passes(repo: Repo) -> None:
    repo.commit({"docs/a.md": "Use 192.0.2.10, 2001:db8::1:2 or 192.168.1.10 at 12:34:56.\n"})
    code, out = repo.scan()
    assert (code, out.strip()) == (0, "leak-scan: clean (1 commits)")


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        (f"host = {SECRET}", "denylist"),
        (f"host = {SECRET.upper()}", "denylist"),
        (f"ip = {PRIVATE}", "address"),
        (f"url = http://{PRIVATE}:8123/x", "address"),
        ("ip = " + "fd12:3456" + ":789a::1", "address"),
        ("ip = " + ".".join(["010", "077", "003", "009"]), "address"),
        (f"ping {LOCAL}", "internal-name"),
        ("http://nas01" + ".home/x", "internal-name"),
        ("nas01" + ".home:8123", "internal-name"),
        (f"++ b/{SECRET}", "denylist"),  # looks like a header of the diff
    ],
)
def test_a_finding_stops_and_its_text_stays_out_of_the_log(
    repo: Repo, line: str, rule: str
) -> None:
    head = repo.commit({"docs/a.md": f"first\n{line}\nlast\n"})
    code, out = repo.scan()
    assert code == 1
    assert f"{head[:10]} docs/a.md:2: {rule}" in out
    for text in (SECRET, PRIVATE, LOCAL, "fd12:3456"):
        assert text not in out.lower()


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-be"])
@pytest.mark.parametrize("text", ["n\u00e1kup-srv", "n\u00e1kup\u00ad-\u200bsrv"])
def test_letters_outside_ascii_and_invisible_ones_are_read(
    repo: Repo, encoding: str, text: str
) -> None:
    (repo.path / "a.csv").write_bytes(f"id\r\n{text}\r\n".encode(encoding))
    repo.commit({})
    assert repo.scan(denied="n\u00e1kup-srv")[0] == 1


@pytest.mark.parametrize("encoding", ["cp1250", "iso-8859-2", "cp1252"])
def test_an_export_in_an_older_encoding_is_read(repo: Repo, encoding: str) -> None:
    (repo.path / "a.csv").write_bytes("id\r\nn\u00e1kup-srv\r\n".encode(encoding))
    repo.commit({})
    assert repo.scan(denied="n\u00e1kup-srv")[0] == 1


@pytest.mark.parametrize("code", [0x34F, 0x180E, 0x202E, 0x2063, 0x2069, 0xFE0F, 0xE0041, 0xE0100])
def test_no_invisible_character_hides_a_name(repo: Repo, code: int) -> None:
    repo.commit({"a.txt": f"{SECRET[:4]}{chr(code)}{SECRET[4:]}\n"})
    assert repo.scan()[0] == 1


def test_every_format_character_and_variation_selector_is_removed() -> None:
    """All of them, so that a range lost from the list fails here."""
    ignored = [0x34F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFFA0]
    ignored += [*range(0x180B, 0x1810), *range(0xFE00, 0xFE10), *range(0xE0000, 0xE1000)]
    codes = range(sys.maxunicode + 1)
    ignored += [c for c in codes if unicodedata.category(chr(c)) == "Cf"]
    assert not [hex(c) for c in ignored if leak_scan.fold(f"na{chr(c)}me") != "name"]
    # Nothing that can be seen is lost: letters, digits, marks, punctuation.
    kept = [c for c in codes if unicodedata.category(chr(c))[0] in "LNPS" and c not in ignored]
    assert not [hex(c) for c in kept if not leak_scan.fold(chr(c))]


def test_a_short_local_address_is_found_and_code_is_not_a_host(repo: Repo) -> None:
    repo.commit(
        {"a.py": "x = self.local.y + self.local_z + a.internal.b + Path.home()\nt = 12:30:45\n"}
    )
    assert repo.scan()[0] == 0
    for address in ("fd00" + "::1", "2a02" + "::5", "fd12:3456" + "::/32"):
        repo.base = repo.commit({"b.txt": "x\n"})
        repo.commit({"b.txt": f"{address}\n"})
        assert repo.scan()[0] == 1


def test_the_lock_file_may_hold_versions_but_no_hosts(repo: Repo) -> None:
    repo.commit({"uv.lock": f'version = "{PRIVATE}"\nurl = "https://example.org/{PRIVATE}.whl"\n'})
    assert repo.scan()[0] == 0
    for name, line, rule in (
        ("uv.lock", f"https://{LOCAL}/simple", "internal-name"),
        ("uv.lock", f'"http://{PRIVATE}:8080/x"', "address"),
        ("docs/uv.lock", PRIVATE, "address"),
        ("my.lock", PRIVATE, "address"),
    ):
        repo.base = repo.commit({"uv.lock": "", "docs/uv.lock": "", "my.lock": ""})
        repo.commit({name: f"{line}\n"})
        code, out = repo.scan()
        assert code == 1
        assert f" {name}:1: {rule}" in out


@pytest.mark.parametrize("entry", [PRIVATE, LOCAL])
def test_the_allowlist_takes_no_new_entry(repo: Repo, entry: str) -> None:
    listed = (ROOT / "scripts/leak_scan_allow.txt").read_text(encoding="utf-8")
    repo.commit({"scripts/leak_scan_allow.txt": listed})
    assert repo.scan()[0] == 0
    repo.commit({"scripts/leak_scan_allow.txt": f"{listed}{entry}\n"})
    assert repo.scan()[0] == 1


def test_the_first_commit_is_read_whatever_the_settings(repo: Repo) -> None:
    repo.git("config", "log.showRoot", "false")
    repo.git("checkout", "-q", "--orphan", "new")
    head = repo.commit({"a.txt": f"{SECRET}\n"})
    refs = f"refs/heads/new {head} refs/heads/new {'0' * 40}\n"
    assert repo.scan("--pre-push", "origin", stdin=refs)[0] == 1


def test_a_line_removed_by_a_later_commit_is_still_public(repo: Repo) -> None:
    repo.commit({"a.txt": f"{SECRET}\n"})
    repo.commit({"a.txt": "clean\n"})
    assert repo.scan()[0] == 1


@pytest.mark.parametrize("where", ["file name", "message", "author", "binary", "lock", "allow"])
def test_every_place_is_read(repo: Repo, where: str) -> None:
    files: dict[str, str | None] = {
        "file name": {f"docs/{SECRET}.md": ""},
        "binary": {"a.bin": f"\0\1\n{SECRET}\0"},
        "lock": {"uv.lock": f"{SECRET}\n"},
        "allow": {"scripts/leak_scan_allow.txt": f"{SECRET}\n"},
    }.get(where, {"a.txt": "x\n"})
    repo.commit(files, message=f"at {SECRET}" if where == "message" else "change")
    if where == "author":
        repo.git("commit", "--amend", "-q", "--no-edit", f"--author=T <t@{SECRET}>")
    code, out = repo.scan()
    assert code == 1
    assert SECRET not in out


def test_a_line_added_by_hand_in_a_merge_is_read(repo: Repo) -> None:
    repo.git("checkout", "-q", "-b", "side")
    repo.commit({"b.txt": "b\n"})
    repo.git("checkout", "-q", "main")
    repo.commit({"c.txt": "c\n"})
    repo.git("merge", "-q", "--no-commit", "side")
    repo.commit({"c.txt": f"c\n{SECRET}\n"}, message="merge")
    assert repo.scan()[0] == 1


@pytest.mark.parametrize("denied", [None, "", "# only a comment\n", "abc"])
def test_without_a_usable_denylist_nothing_passes(repo: Repo, denied: str | None) -> None:
    code, out = repo.scan(denied=denied)
    assert code == 2
    assert "not verified" in out


def test_errors_never_pass_and_show_no_text(repo: Repo, tmp_path: Path) -> None:
    for args in (("--range", f"{SECRET}..HEAD"), ("--range", "HEAD..HEAD", "--event", SECRET)):
        code, out = repo.scan(*args)
        assert code == 2
        assert SECRET not in out
    missing = str(tmp_path / SECRET)
    code, out = repo.scan(XOMTRA_LEAK_DENYLIST_FILE=missing)
    assert code == 2
    assert SECRET not in out


@pytest.mark.parametrize("field", ["title", "body", "ref", None])
def test_the_text_of_the_pull_request_is_read(
    repo: Repo, tmp_path: Path, field: str | None
) -> None:
    text = {"title": "t", "body": "b\nc", "ref": "r"} | ({field: f"x {SECRET}"} if field else {})
    pull = {"title": text["title"], "body": text["body"], "head": {"ref": text["ref"]}}
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": pull}), encoding="utf-8")
    code, out = repo.scan("--range", "HEAD..HEAD", "--event", str(event))
    assert code == (1 if field else 0)
    assert SECRET not in out


def test_the_hook_stops_the_push(repo: Repo, tmp_path: Path) -> None:
    bare = tmp_path / "remote.git"
    repo.git("init", "-q", "--bare", str(bare))
    repo.git("remote", "add", "origin", str(bare))
    for name in ("leak_scan.py", "leak_scan_allow.txt", "hooks/pre-push"):
        target = repo.path / "scripts" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / "scripts" / name).read_bytes())
        target.chmod(0o755)
    repo.base = repo.commit({}, message="scan")
    repo.git("config", "core.hooksPath", "scripts/hooks")
    env = os.environ | {"XOMTRA_LEAK_DENYLIST": SECRET}

    def push(ref: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            ["git", "push", "origin", ref],  # noqa: S607
            cwd=repo.path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    assert push("main").returncode == 0
    repo.commit({"a.txt": f"{SECRET}\n"})
    stopped = push("main")
    assert stopped.returncode != 0
    assert SECRET not in stopped.stdout + stopped.stderr
    assert repo.git("ls-remote", "origin", "main").split()[0] == repo.base
    repo.git("reset", "-q", "--hard", repo.base)
    repo.git("-c", "tag.gpgsign=false", "tag", "-a", "v1", "-m", f"at {SECRET}")
    assert push("v1").returncode != 0
    assert push("main:other").returncode == 0
    assert push(":other").returncode == 0  # a deletion has nothing to scan


def test_the_repository_itself_passes_the_generic_rules() -> None:
    env = os.environ | {"XOMTRA_LEAK_DENYLIST": "no-such-text-anywhere-" + "in-the-repository"}
    run = subprocess.run(  # noqa: S603
        [sys.executable, SCRIPT, "--tree", "HEAD"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout
