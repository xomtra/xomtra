"""Independent negative tests of the scan for internal data (ADR 139, H5).

Written by another session than ``scripts/leak_scan.py`` (ADR 104 point 3), from ADR 139
part B (row "leak into the public repository"): whatever a push publishes is read, a
finding stops it, anything that could not be read is "not verified", and the output never
holds the text found. Real git repositories, no network, no helper of the author's tests.

All values are placeholders, put together at run time so that this file passes the scan.
Gaps are ``xfail(strict=True)`` with the finding ID ``N338-n`` (ADR 120 point 4).
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "leak_scan.py"
HOOK = ROOT / "scripts" / "hooks" / "pre-push"
WORKFLOW = ROOT / ".github" / "workflows" / "leak-scan.yml"

DENIED = "vault-one.placeholder.example"
# Private on purpose: the scan accepts the documentation ranges. No real host.
ADDRESS = ".".join(("10", "66", "7", "8"))
ADDRESS6 = ":".join(("fd00", "aaaa", "bbbb", "", "7"))
NAME = "printer7" + ".lan"
SAMPLES = {"denylist": DENIED, "address": ADDRESS, "internal-name": NAME}
ZERO = "0" * 40
CLEAN, FOUND, NOT_VERIFIED = 0, 1, 2


class Clone:
    """A git repository with one clean commit, ``start``."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self.git("init", "-q", "-b", "main")
        self.start = self.commit("start", {"a.txt": b"a\n"})

    def try_git(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        identity = {
            "GIT_AUTHOR_NAME": "A",
            "GIT_AUTHOR_EMAIL": "a@example.org",
            "GIT_COMMITTER_NAME": "C",
            "GIT_COMMITTER_EMAIL": "c@example.org",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        return subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=self.path,
            env=clean_env() | identity | env,
            capture_output=True,
            text=True,
            check=False,
        )

    def git(self, *args: str, **env: str) -> str:
        run = self.try_git(*args, **env)
        assert run.returncode == 0, run.stderr
        return run.stdout.strip()

    def commit(self, message: str, files: dict[str, bytes], **env: str) -> str:
        for name, data in files.items():
            file = self.path / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message, **env)
        return self.git("rev-parse", "HEAD")


def clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith(("XOMTRA_LEAK", "GIT_"))}


def scan(clone: Clone, *args: str, stdin: str = "", **env: str) -> tuple[int, str]:
    """Runs the script; whatever the result, no sample may be in the output."""
    if not any(k.startswith("XOMTRA_LEAK") for k in env):
        env["XOMTRA_LEAK_DENYLIST"] = f"other-entry\n{DENIED}\n"
    run = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(SCRIPT), *(args or ("--range", f"{clone.start}..HEAD"))],
        cwd=clone.path,
        env=clean_env() | env,
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )
    output = run.stdout + run.stderr
    for text in (*SAMPLES.values(), ADDRESS6):
        assert text not in output.lower()
    return run.returncode, output


def pushed(clone: Clone, sha: str, ref: str) -> tuple[int, str]:
    return scan(clone, "--pre-push", "origin", stdin=f"{ref} {sha} {ref} {ZERO}\n")


@pytest.fixture
def clone(tmp_path: Path) -> Clone:
    return Clone(tmp_path / "clone")


# --- 1. what a commit publishes ----------------------------------------------------------


@pytest.mark.parametrize("rule", SAMPLES)
@pytest.mark.parametrize(
    "form",
    ["{}", "({})", '"{}"', "x={};", "user@{}", "https://{}:8443/a?b", "{}.", "{}, next", "\t{}\r"],
)
def test_each_rule_finds_its_text_in_common_forms(clone: Clone, rule: str, form: str) -> None:
    clone.commit("c", {"docs/x.md": form.format(SAMPLES[rule]).encode()})
    code, output = scan(clone)
    assert code == FOUND
    assert f"docs/x.md:1: {rule}" in output


@pytest.mark.parametrize("rule", SAMPLES)
@pytest.mark.parametrize("place", ["file", "message", "author", "committer", "branch", "tag"])
def test_each_rule_reads_each_place(clone: Clone, rule: str, place: str) -> None:
    text = SAMPLES[rule]
    ref = "refs/heads/topic"
    if place == "file":
        sha = clone.commit("c", {f"d/{text}/x.txt": b"x\n"})
    elif place == "message":
        sha = clone.commit(f"subject\n\nbody {text}\n", {})
    elif place in ("author", "committer"):
        who = f"GIT_{place.upper()}_NAME"
        sha = clone.commit("c", {}, **{who: f"root at {text}"})
    else:
        sha = clone.start
        ref = f"refs/{'heads' if place == 'branch' else 'tags'}/x-{text}"
    assert pushed(clone, sha, ref)[0] == FOUND


@pytest.mark.parametrize(
    "key_value",
    [
        "diff.noprefix=true",
        "diff.mnemonicPrefix=true",
        "diff.interHunkContext=9",
        "diff.external=true",
        "diff.renames=copies",
        "color.ui=always",
        "core.quotePath=true",
        "log.showSignature=true",
    ],
)
def test_the_git_settings_of_a_clone_do_not_blind_the_scan(clone: Clone, key_value: str) -> None:
    clone.git("config", *key_value.split("=", 1))
    clone.commit("c", {"d/x.txt": f"one\n{DENIED}\nthree\n".encode()})
    code, output = scan(clone)
    assert code == FOUND
    assert "d/x.txt:2: denylist" in output


@pytest.mark.parametrize("attributes", ["-diff", "binary", "-text diff=own", "linguist-generated"])
def test_attributes_do_not_hide_a_file(clone: Clone, attributes: str) -> None:
    clone.commit(
        "c", {".gitattributes": f"*.x {attributes}\n".encode(), "q.x": f"{ADDRESS}\n".encode()}
    )
    clone.git("config", "diff.own.textconv", "true")
    assert scan(clone)[0] == FOUND


def test_a_renamed_file_and_a_symlink_are_read(clone: Clone) -> None:
    (clone.path / NAME).mkdir()
    clone.git("mv", "a.txt", f"{NAME}/a.txt")
    clone.commit("rename", {})
    assert scan(clone)[0] == FOUND
    clone.git("reset", "-q", "--hard", clone.start)
    (clone.path / "link").symlink_to(f"/mnt/{NAME}/share")
    clone.commit("link", {})
    assert scan(clone)[0] == FOUND


@pytest.mark.parametrize("rule", SAMPLES)
def test_a_finding_in_a_file_with_an_internal_name_hides_the_name(clone: Clone, rule: str) -> None:
    clone.commit("c", {f"{SAMPLES[rule]}/x.txt": f"ok\n{SAMPLES[rule]}\n".encode()})
    code, output = scan(clone)  # scan() refuses every sample in the output
    assert code == FOUND
    assert f":2: {rule}" in output


def test_a_commit_only_in_the_side_of_a_merge_is_read(clone: Clone) -> None:
    clone.git("checkout", "-q", "-b", "side")
    clone.commit("leak", {"s.txt": f"{DENIED}\n".encode()})
    clone.commit("undo", {"s.txt": b"s\n"})
    clone.git("checkout", "-q", "main")
    clone.commit("m", {"m.txt": b"m\n"})
    clone.git("merge", "-q", "--no-edit", "side")
    assert scan(clone)[0] == FOUND


def test_a_file_name_with_special_characters_is_reported_without_them(clone: Clone) -> None:
    clone.commit("c", {'d/"q"\n::error::x.txt': f"{DENIED}\n".encode()})
    code, output = scan(clone)
    assert code == FOUND
    # No line of the log starts as a workflow command.
    assert not [x for x in output.splitlines() if not x.startswith("leak-scan: ")]


# N338-1 (high), fixed in 0b78acf.
@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("rule", SAMPLES)
def test_a_utf_16_file_is_read(clone: Clone, rule: str, encoding: str) -> None:
    clone.commit("c", {"export.csv": f"id\r\n{SAMPLES[rule]}\r\nend\r\n".encode(encoding)})
    assert scan(clone)[0] == FOUND


# N338-2 (medium), fixed in 0b78acf.
@pytest.mark.parametrize(
    "form", [r'"hosts:\n{}"', r'"a\t{}"', "backup_{}.tar", "{}_old"], ids=["n", "t", "pre", "post"]
)
@pytest.mark.parametrize("address", [ADDRESS, ADDRESS6], ids=["v4", "v6"])
def test_an_address_glued_to_a_word_is_found(clone: Clone, form: str, address: str) -> None:
    clone.commit("c", {"x.json": form.format(address).encode()})
    assert scan(clone)[0] == FOUND


# N338-2 (medium), fixed in 0b78acf.
@pytest.mark.parametrize("form", ["{}.log", "{}.csv", "{}_old"])
def test_a_host_name_in_the_name_of_an_export_is_found(clone: Clone, form: str) -> None:
    clone.commit("c", {form.format(NAME): b"x\n"})
    assert scan(clone)[0] == FOUND


@pytest.mark.parametrize("form", ["{}.log", "{}.csv", "{}.txt"])
def test_a_host_name_before_an_extension_in_a_line_is_found(clone: Clone, form: str) -> None:
    clone.commit("c", {"x.md": f"see {form.format(NAME)} there\n".encode()})
    assert scan(clone)[0] == FOUND


def test_control_code_that_looks_like_a_local_name_passes(clone: Clone) -> None:
    clone.commit("c", {"x.py": b"a = self.local.y + self.local_z + cfg.internal.b\n"})
    assert scan(clone)[0] == CLEAN


# N338-9 (medium), fixed in 35c19dc.
@pytest.mark.parametrize("form", ["{}.json", "{}.xml", "{}.conf", "{}.pem", "{}_old"])
@pytest.mark.parametrize("name", [NAME, "printer7.home" + ".arpa"])
def test_a_name_that_is_never_code_is_found_before_anything(
    clone: Clone, name: str, form: str
) -> None:
    clone.commit("c", {"x.md": f"see {form.format(name)} there\n".encode()})
    assert scan(clone)[0] == FOUND


# N338-9 (medium), fixed in 35c19dc.
def test_a_host_name_before_a_dash_in_a_file_name_is_found(clone: Clone) -> None:
    clone.commit("c", {f"{NAME}-2026-12.csv": b"x\n"})
    assert scan(clone)[0] == FOUND


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="N338-11 (low): a short public IPv6 address and a short local prefix are not seen",
)
@pytest.mark.parametrize("address", ["2a02" + "::5", "fd12:3456" + "::/32"])
def test_a_short_ipv6_address_is_found(clone: Clone, address: str) -> None:
    clone.commit("c", {"x.md": f"route {address} there\n".encode()})
    assert scan(clone)[0] == FOUND


# N338-3 (low), fixed in 0b78acf.
def test_a_line_added_by_hand_in_an_octopus_merge_is_read(clone: Clone) -> None:
    for side in ("one", "two"):
        clone.git("checkout", "-q", "-b", side, clone.start)
        clone.commit(side, {f"{side}.txt": b"x\n"})
    clone.git("checkout", "-q", "main")
    clone.commit("m", {"m.txt": b"m\n"})
    clone.git("merge", "-q", "--no-commit", "one", "two")
    clone.commit("merge", {"m.txt": f"{DENIED}\n".encode()})
    assert len(clone.git("show", "-s", "--format=%P").split()) == 3
    assert scan(clone)[0] == FOUND


# --- 2. the push -------------------------------------------------------------------------


def test_one_bad_ref_among_good_ones_stops_the_push(clone: Clone) -> None:
    clone.git("checkout", "-q", "-b", "bad")
    bad = clone.commit("bad", {"b.txt": f"{NAME}\n".encode()})
    lines = [
        f"refs/heads/main {clone.start} refs/heads/main {ZERO}",
        f"(delete) {ZERO} refs/heads/old {clone.start}",
        f"refs/heads/bad {bad} refs/heads/bad {ZERO}",
    ]
    assert scan(clone, "--pre-push", "origin", stdin="\n".join(lines) + "\n")[0] == FOUND


def test_only_what_this_remote_has_counts_as_public(clone: Clone) -> None:
    head = clone.commit("bad", {"b.txt": f"{DENIED}\n".encode()})
    clone.git("update-ref", "refs/remotes/private/main", head)
    assert pushed(clone, head, "refs/heads/main")[0] == FOUND


@pytest.mark.parametrize("lines", ["garbage\n", f"a {'1' * 40} refs/heads/a {ZERO}\n"])
def test_refs_that_cannot_be_read_are_not_verified(clone: Clone, lines: str) -> None:
    assert scan(clone, "--pre-push", "origin", stdin=lines)[0] == NOT_VERIFIED


# N338-4 (low), fixed in 0b78acf.
@pytest.mark.parametrize("kind", ["blob", "tree", "tag of a blob", "tag of a tag"])
def test_an_object_that_is_no_commit_does_not_pass(clone: Clone, kind: str) -> None:
    clone.commit("bad", {"b.txt": f"{DENIED}\n".encode()})
    blob, tree = clone.git("rev-parse", "HEAD:b.txt"), clone.git("rev-parse", "HEAD^{tree}")
    clone.git("reset", "-q", "--hard", clone.start)
    if kind == "tag of a tag":
        clone.git("tag", "-a", "inner", "-m", DENIED)
    target = {"tag of a blob": blob, "tag of a tag": "inner"}.get(kind)
    if target:
        clone.git("tag", "-a", "outer", "-m", "fine", target)
    sha = {"blob": blob, "tree": tree}.get(kind) or clone.git("rev-parse", "outer")
    # The message of an inner tag can be read; content without a commit is not verified.
    expected = FOUND if kind == "tag of a tag" else NOT_VERIFIED
    assert pushed(clone, sha, "refs/tags/outer")[0] == expected


# N338-5 (low), fixed in 0b78acf.
def test_a_replaced_commit_is_read_as_it_is_pushed(clone: Clone) -> None:
    bad = clone.commit("bad", {"b.txt": f"{DENIED}\n".encode()})
    clone.git("reset", "-q", "--hard", clone.start)
    good = clone.commit("good", {"b.txt": b"fine\n"})
    clone.git("replace", bad, good)
    assert pushed(clone, bad, "refs/heads/main")[0] == FOUND


class TestHook:
    @pytest.fixture
    def hooked(self, clone: Clone, tmp_path: Path) -> Clone:
        for source in (SCRIPT, SCRIPT.with_name("leak_scan_allow.txt"), HOOK):
            target = clone.path / source.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source, target)  # with its mode: git ignores a hook without +x
        clone.commit("scan", {})
        clone.git("init", "-q", "--bare", str(tmp_path / "public.git"))
        clone.git("remote", "add", "origin", str(tmp_path / "public.git"))
        clone.git("config", "core.hooksPath", "scripts/hooks")
        return clone

    def refused(self, clone: Clone, *args: str, **env: str) -> None:
        run = clone.try_git("push", *args, **env)
        assert run.returncode != 0
        assert DENIED not in run.stdout + run.stderr
        assert clone.git("ls-remote", "origin") == ""

    def test_control_a_clean_push_passes(self, hooked: Clone) -> None:
        hooked.git("push", "-q", "origin", "main", XOMTRA_LEAK_DENYLIST=DENIED)
        assert hooked.git("ls-remote", "origin") != ""

    def test_without_a_denylist_nothing_is_pushed(self, hooked: Clone) -> None:
        self.refused(hooked, "origin", "main")

    def test_a_branch_without_the_script_is_not_pushed(self, hooked: Clone) -> None:
        # The hook itself stays (an absolute hooksPath), the script is gone.
        hooks = hooked.path.parent / "hooks"
        shutil.copytree(hooked.path / "scripts/hooks", hooks)
        hooked.git("config", "core.hooksPath", str(hooks))
        hooked.git("rm", "-q", "-r", "scripts")
        hooked.commit("without", {})
        self.refused(hooked, "origin", "main", XOMTRA_LEAK_DENYLIST=DENIED)

    @pytest.mark.parametrize("how", ["folder", "worktree", "url", "all", "tags"])
    def test_every_way_to_push_through_the_hook_is_stopped(self, hooked: Clone, how: str) -> None:
        hooked.commit("bad", {"sub/b.txt": f"{DENIED}\n".encode()})
        env = {"XOMTRA_LEAK_DENYLIST": DENIED}
        url = hooked.git("remote", "get-url", "origin")
        if how == "folder":
            self.refused(hooked, "origin", "main", **env)
            run = hooked.try_git("-C", "sub", "push", "origin", "main", **env)
            assert "denylist" in run.stdout + run.stderr
        elif how == "worktree":
            hooked.git("worktree", "add", "-q", "-b", "wt", "../wt")
            run = hooked.try_git("-C", "../wt", "push", "origin", "wt", **env)
            assert "denylist" in run.stdout + run.stderr
        elif how == "tags":
            hooked.git("tag", "light")
            self.refused(hooked, "origin", "--tags", **env)
        else:
            self.refused(hooked, *{"url": (url, "main"), "all": ("--all", "origin")}[how], **env)
        assert hooked.git("ls-remote", "origin") == ""


# --- 3. the denylist: whatever is wrong with it, the scan does not pass ------------------


@pytest.mark.parametrize("entry", [DENIED.upper(), f"  {DENIED}\t", f"#x\r\n{DENIED}\r\n"])
def test_the_form_of_an_entry_does_not_matter(clone: Clone, entry: str) -> None:
    clone.commit("c", {"x.txt": DENIED.encode()})
    assert scan(clone, XOMTRA_LEAK_DENYLIST=entry)[0] == FOUND


def test_the_file_and_the_variable_both_count(clone: Clone, tmp_path: Path) -> None:
    clone.commit("c", {"x.txt": DENIED.encode()})
    listed, other = tmp_path / "listed", tmp_path / "other"
    listed.write_text(DENIED, encoding="utf-8")
    other.write_text("other-entry", encoding="utf-8")
    for text, file in (("other-entry", listed), (DENIED, other)):
        code, _ = scan(clone, XOMTRA_LEAK_DENYLIST=text, XOMTRA_LEAK_DENYLIST_FILE=str(file))
        assert code == FOUND


@pytest.mark.parametrize("data", [b"", b"# none\n", b"\xff\xfeo\0t\0h\0e\0r\0", None])
def test_a_file_without_a_usable_entry_is_not_verified(
    clone: Clone, tmp_path: Path, data: bytes | None
) -> None:
    file = tmp_path / "list"
    if data is None:
        file.mkdir()
    else:
        file.write_bytes(data)
    code, output = scan(clone, XOMTRA_LEAK_DENYLIST_FILE=str(file))
    assert code == NOT_VERIFIED
    assert "denylist" in output
    file = tmp_path / "usable"  # the same range passes with a usable list
    file.write_text("other-entry", encoding="utf-8")
    assert scan(clone, XOMTRA_LEAK_DENYLIST_FILE=str(file))[0] == CLEAN


def test_the_allowlist_never_overrides_the_denylist(clone: Clone) -> None:
    allowed = (SCRIPT.with_name("leak_scan_allow.txt")).read_text(encoding="utf-8").split()[-1]
    clone.commit("c", {"x.txt": f"{allowed}\n".encode()})
    assert scan(clone)[0] == CLEAN
    assert scan(clone, XOMTRA_LEAK_DENYLIST=allowed)[0] == FOUND


# N338-6 (medium), fixed in 0b78acf.
@pytest.mark.parametrize("text", [f"\ufeff{DENIED}\nother-entry\n", f"{DENIED}  # the backup\n"])
def test_an_entry_never_goes_out_of_use_silently(clone: Clone, tmp_path: Path, text: str) -> None:
    clone.commit("c", {"x.txt": DENIED.encode()})
    file = tmp_path / "list"
    file.write_text(text, encoding="utf-8")
    assert scan(clone, XOMTRA_LEAK_DENYLIST_FILE=str(file))[0] == FOUND


# --- 4. the check of the pull request ----------------------------------------------------


@pytest.mark.parametrize("rule", SAMPLES)
@pytest.mark.parametrize("field", ["title", "body", "branch"])
def test_the_pull_request_is_read_by_every_rule(
    clone: Clone, tmp_path: Path, rule: str, field: str
) -> None:
    text = {"title": "t", "body": None, "branch": "b"} | {field: f"a {SAMPLES[rule]}"}
    pull = {"title": text["title"], "body": text["body"], "head": {"ref": text["branch"]}}
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": pull}), encoding="utf-8")
    assert scan(clone, "--range", "HEAD..HEAD", "--event", str(event))[0] == FOUND


@pytest.mark.parametrize("payload", ["", "[]", "{}", '{"pull_request": {"title": "t"}}'])
def test_a_broken_event_is_not_verified(clone: Clone, tmp_path: Path, payload: str) -> None:
    event = tmp_path / "event.json"
    pull = {"title": "t", "body": None, "head": {"ref": "b"}}
    for text, expected in ((json.dumps({"pull_request": pull}), CLEAN), (payload, NOT_VERIFIED)):
        event.write_text(text, encoding="utf-8")
        assert scan(clone, "--range", "HEAD..HEAD", "--event", str(event))[0] == expected


@pytest.mark.parametrize("revisions", ["", "nowhere..HEAD", f"{'1' * 40}..HEAD"])
def test_a_range_that_cannot_be_read_is_not_verified(clone: Clone, revisions: str) -> None:
    assert scan(clone, "--range", revisions)[0] == NOT_VERIFIED


# N338-7 (low), fixed in 0b78acf.
@pytest.mark.parametrize("revisions", ["..HEAD", "HEAD.."])
def test_half_a_range_is_not_verified(clone: Clone, revisions: str) -> None:
    clone.commit("c", {"x.txt": DENIED.encode()})
    assert scan(clone, "--range", revisions)[0] == NOT_VERIFIED


def workflow() -> dict[Any, Any]:
    loaded: dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return loaded


def test_the_workflow_runs_nothing_of_the_head_and_gives_the_secret_to_one_step() -> None:
    flow = workflow()
    # yaml reads the key ``on`` as True. pull_request_target would give forks the secret.
    assert set(flow[True]) == {"pull_request"}
    assert {"synchronize", "edited", "opened", "reopened"} <= set(
        flow[True]["pull_request"]["types"]
    )
    assert flow["permissions"] == {}
    assert list(flow["jobs"]) == ["leak-scan"]
    job = flow["jobs"]["leak-scan"]
    assert job["permissions"] == {"contents": "read"}
    assert not {"if", "continue-on-error", "env"} & set(job)
    runs = [s for s in job["steps"] if "run" in s]
    assert len(runs) == 1
    assert [s for s in job["steps"] if "secrets." in json.dumps(s)] == runs
    assert not {"if", "continue-on-error", "shell"} & set(runs[0])
    # -I: no module next to the script or in the head shadows the standard library.
    assert runs[0]["run"].startswith("python3 -I ../base/scripts/leak_scan.py ")
    assert "${{" not in runs[0]["run"]
    assert not re.search(r"[|;&]", runs[0]["run"])
    for step in job["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", step["uses"])
            assert step["with"]["persist-credentials"] is False


def test_the_script_comes_only_from_the_base_and_the_history_from_the_head() -> None:
    """No third checkout: with a fallback to the PR its script would run with the secret."""
    steps = workflow()["jobs"]["leak-scan"]["steps"]
    assert ["uses" in s for s in steps] == [True, True, False]
    base, head = (s["with"] for s in steps[:2])
    assert not [s for s in steps if "if" in s]
    assert base["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert base["path"] == "base"
    assert head["ref"] == "${{ github.event.pull_request.head.sha }}"
    assert head["path"] == "head"
    assert head["fetch-depth"] == 0


def test_a_base_without_the_script_fails_the_check(tmp_path: Path) -> None:
    """Also when the PR brings a script that would pass."""
    (tmp_path / "base").mkdir()
    for folder in ("head/scripts", "head/base/scripts"):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "leak_scan.py").write_text("print('ran')\n", encoding="utf-8")
    command = workflow()["jobs"]["leak-scan"]["steps"][-1]["run"]
    run = subprocess.run(  # noqa: S603
        ["bash", "-e", "-c", command],  # noqa: S607
        cwd=tmp_path / "head",
        env=clean_env() | {"XOMTRA_LEAK_DENYLIST": DENIED, "BASE": "a", "HEAD": "b"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode != 0
    assert "ran" not in run.stdout
    assert "base/scripts/leak_scan.py" in run.stderr
