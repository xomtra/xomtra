"""Independent negative tests of the check of the published images (ADR 144 points 3 and 8).

Written by a session other than the author of PR #356. The author's tests plant items in
the real packages; these run the script from its command line over small image archives
with a stand-in for ``docker``, and look at what must end in a refusal: an image, a list or
an answer of the server that is damaged, empty or incomplete, and a workflow that would
publish without the check. ``mutate_release_contents.py`` next to this file plants
deliberate errors in the script and the workflow; every one has to fail here.
"""

import importlib.util
import io
import json
import re
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SITE = "app/.venv/lib/python3.13/site-packages"
WORKFLOWS = ROOT / ".github/workflows"
KINDS = ("tools", "resources", "resource_templates", "prompts")
SHA = "0123456789abcdef0123456789abcdef01234567"
REPO = "https://github.com/xomtra/xomtra"


def load(name: str, path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


contents = load("release_contents_negative", "scripts/ci/release_contents.py")
rules = load("pr_rules_negative", "scripts/pr_rules.py")

LOCK = """
[[package]]
name = "Some.Library"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "from-git"
source = { git = "https://git.example/from-git" }
[[package]]
name = "other-index"
source = { registry = "https://index.example/simple" }
"""
LIST = """
[images.xomtra-mcp]
packages = ["xomtra-mcp"]
loose = ["/app/start.py"]
[images.xomtra-addon]
packages = ["hacore", "xomtra-mcp"]
loose = ["/app/start.py"]
[images.xomtra-caddy]
packages = []
loose = []
[packages.hacore]
libraries = []
clients = []
tables = ["states"]
[packages.xomtra-mcp]
libraries = ["httpx2"]
clients = ["xomtra_mcp.server: httpx2"]
tables = []
[mcp]
tools = ["whoami"]
resources = []
resource_templates = []
prompts = []
"""
SERVER = b"import httpx2\n@mcp.tool(annotations=1)\ndef whoami(): ...\n"
CORE = b's = f"CREATE TABLE {lake}.states (x INT)"\n'
ANSWER: dict[str, list[str]] = {"tools": ["whoami"], **{kind: [] for kind in KINDS[1:]}}
type Image = dict[str, bytes]


def install(image: Image, name: str, files: Image, folder: str = SITE) -> None:
    info = f"{name.replace('-', '_')}-1.0.dist-info"
    image |= {f"{folder}/{path}": data for path, data in files.items()}
    image[f"{folder}/{info}/METADATA"] = f"Metadata-Version: 2.4\nName: {name}\n".encode()
    rows = [*files, f"{info}/METADATA", f"{info}/RECORD"]
    image[f"{folder}/{info}/RECORD"] = "".join(f"{r},,\n" for r in rows).encode()


class Docker:
    """The four commands of docker the script uses."""

    def __init__(self) -> None:
        self.image: Image = {"app/start.py": b"", "etc/hostname": b"x\n"}
        install(self.image, "xomtra-mcp", {"xomtra_mcp/server.py": SERVER})
        install(self.image, "some-library", {"some_library/__init__.py": b"import socket\n"})
        self.links: list[tuple[str, str]] = []  # hard links: name, target
        self.archive: bytes | None = None
        self.answer: str | None = "CONTENTS " + json.dumps(ANSWER) + "\n"
        self.fail = ""
        self.calls: list[tuple[str, ...]] = []

    def with_core(self) -> None:
        install(self.image, "hacore", {"hacore/lake.py": CORE})

    def packed(self) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            folder = tarfile.TarInfo("app")
            folder.type = tarfile.DIRTYPE
            tar.addfile(folder)
            for name, data in self.image.items():
                member = tarfile.TarInfo(name)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
            for name, target in self.links:
                member = tarfile.TarInfo(name)
                member.type, member.linkname = tarfile.LNKTYPE, target
                tar.addfile(member)
        return buffer.getvalue()

    def __call__(self, command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        assert command[0] == "docker"
        self.calls.append(tuple(command[1:]))
        verb = command[1]
        if verb == self.fail:
            if options.get("check"):
                raise subprocess.CalledProcessError(1, command)
            return subprocess.CompletedProcess(command, 1, stdout="")
        if verb == "export":
            data = self.packed() if self.archive is None else self.archive
            Path(command[command.index("--output") + 1]).write_bytes(data)
        out = {"create": "container1\n", "run": self.answer or ""}.get(verb, "")
        return subprocess.CompletedProcess(command, 0, stdout=out)


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Docker:
    fake = Docker()
    (tmp_path / "uv.lock").write_text(LOCK, encoding="utf-8")
    (tmp_path / "list.toml").write_text(LIST, encoding="utf-8")
    monkeypatch.setattr(contents, "ROOT", tmp_path)
    monkeypatch.setattr(contents, "LIST", tmp_path / "list.toml")
    monkeypatch.setattr(contents.subprocess, "run", fake)
    return fake


def verdict(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    """The exit status; an exception ends the step as well."""
    monkeypatch.setattr(sys, "argv", ["release_contents.py", *args])
    status: int = contents.main()
    return status


REFERENCE = "ghcr.io/xomtra/xomtra-mcp@sha256:" + "a" * 64


@pytest.fixture
def refused(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Any:
    """Asserts that the image is refused with this message, and that nothing else is wrong."""

    def assert_refused(*messages: str, image: str = "xomtra-mcp") -> None:
        assert verdict(monkeypatch, image, REFERENCE) == 1
        lines = [x for x in capsys.readouterr().out.splitlines() if x.startswith("::error::")]
        for message in messages:
            assert [line for line in lines if message in line], lines

    return assert_refused


# --- the image and its archive ---------------------------------------------------------


def test_the_small_images_pass(docker: Docker, monkeypatch: pytest.MonkeyPatch) -> None:
    """The baseline: every refusal below comes from what the test adds."""
    assert verdict(monkeypatch, "xomtra-mcp", REFERENCE) == 0
    docker.with_core()
    for name in ("xomtra-addon", "xomtra-addon-amd64", "xomtra-addon-aarch64"):
        assert verdict(monkeypatch, name, REFERENCE) == 0


def test_the_given_reference_is_examined_and_has_no_network(
    docker: Docker, monkeypatch: pytest.MonkeyPatch
) -> None:
    verdict(monkeypatch, "xomtra-mcp", REFERENCE)
    calls = {call[0]: call for call in docker.calls}
    assert REFERENCE in calls["create"]
    assert "container1" in calls["export"]
    assert REFERENCE in calls["run"]
    assert calls["run"][calls["run"].index("--network") + 1] == "none"
    assert "container1" in calls["rm"]


@pytest.mark.parametrize("command", ["create", "export", "run"])
def test_a_failed_docker_command_is_no_pass(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    docker.fail = command
    with pytest.raises(subprocess.CalledProcessError):
        verdict(monkeypatch, "xomtra-mcp", REFERENCE)


def test_a_damaged_archive_is_no_pass(docker: Docker, monkeypatch: pytest.MonkeyPatch) -> None:
    whole = docker.packed()
    for damaged in (b"", b"not an archive", whole[: whole.index(SERVER) + 5]):
        docker.archive = damaged
        with pytest.raises(tarfile.TarError):
            verdict(monkeypatch, "xomtra-mcp", REFERENCE)
        assert docker.calls[-1][0] == "rm"  # the container does not stay behind


def test_an_empty_image_is_no_pass(docker: Docker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also for the image that has no package of ours."""
    docker.image = {}
    for name in ("xomtra-mcp", "xomtra-caddy"):
        with pytest.raises(contents.UnreadableError):
            verdict(monkeypatch, name, REFERENCE)


def test_a_hard_link_is_read(docker: Docker, refused: Any) -> None:
    docker.image["etc/a"] = b"source: commvault\n"
    docker.links = [("srv/b", "etc/a")]
    refused("/etc/a: names what is forbidden", "/srv/b: names what is forbidden")


@pytest.mark.parametrize("name", ["xomtra-new", "xomtra-addon-riscv64", "xomtra-mcp-amd64", ""])
def test_an_image_without_a_list_is_refused(docker: Docker, refused: Any, name: str) -> None:
    docker.with_core()
    refused("is not on the list", image=name)


@pytest.mark.parametrize("args", [(), ("xomtra-mcp",), ("xomtra-mcp", "a", "b")])
def test_other_arguments_are_no_pass(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    with pytest.raises(ValueError, match="values to unpack"):
        verdict(monkeypatch, *args)


# --- the forbidden package -------------------------------------------------------------


@pytest.mark.parametrize("name", ["commvault", "CommVault", "xomtra-commvault", "cvpysdk"])
def test_the_forbidden_package_fails_when_the_list_allows_it(
    docker: Docker, refused: Any, name: str
) -> None:
    """A pull request that changes the list together with the image."""
    module = name.lower().replace("-", "_")
    install(docker.image, name, {f"{module}/__init__.py": b""})
    listed = LIST.replace(
        'packages = ["xomtra-mcp"]', f'packages = ["{name.lower()}","xomtra-mcp"]'
    )
    listed += f"[packages.{name.lower()}]\nlibraries = []\nclients = []\ntables = []\n"
    contents.LIST.write_text(listed, encoding="utf-8")
    refused("forbidden until Gate β")


def test_the_forbidden_package_fails_as_a_library_of_the_lock(docker: Docker, refused: Any) -> None:
    lock = contents.ROOT / "uv.lock"
    lock.write_text(LOCK.replace("Some.Library", "cvpysdk"), encoding="utf-8")
    install(docker.image, "cvpysdk", {"cvpysdk/__init__.py": b""})
    refused("cvpysdk/__init__.py: forbidden until Gate β")


@pytest.mark.parametrize(
    "path",
    ["usr/lib/commvault/agent", "var/lib/CommVault/x", "app/duckdb_extensions/commvault.ext"],
)
def test_the_forbidden_name_fails_in_every_path(docker: Docker, refused: Any, path: str) -> None:
    docker.image[path] = b""
    refused(f"/{path}: forbidden until Gate β")


def test_the_forbidden_name_fails_in_every_file_of_ours(docker: Docker, refused: Any) -> None:
    docker.image["etc/xomtra.yaml"] = b"\xff\xfe source: COMMVAULT\n"
    docker.image["usr/local/lib/xomtra/start.sh"] = b"exec python -m commvault\n"
    install(
        docker.image,
        "xomtra-mcp",
        {"xomtra_mcp/server.py": SERVER, "xomtra_mcp/policy.yaml": b"commvault: off\n"},
    )
    refused(
        "/etc/xomtra.yaml: names what",
        "/usr/local/lib/xomtra/start.sh: names what",
        "xomtra_mcp/policy.yaml: names what",
    )


# --- packages --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["backups", "from-git", "other-index", "some-library-2"])
def test_a_package_that_is_not_from_pypi_is_ours(docker: Docker, refused: Any, name: str) -> None:
    install(docker.image, name, {f"{name.replace('-', '_')}/__init__.py": b""})
    refused(f"package: {name} is not on the list")


def test_a_package_of_another_image_is_refused(docker: Docker, refused: Any) -> None:
    docker.with_core()
    refused("package: hacore is not on the list")


def test_a_package_outside_the_environment_is_found(docker: Docker, refused: Any) -> None:
    folder = "usr/local/lib/python3.13/site-packages"
    install(docker.image, "backups", {"backups/__init__.py": b""}, folder)
    refused("package: backups is not on the list")


@pytest.mark.parametrize("missing", ["RECORD", "name"])
def test_a_package_without_its_data_is_no_pass(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    install(docker.image, "backups", {"backups/__init__.py": b""})
    if missing == "RECORD":
        del docker.image[f"{SITE}/backups-1.0.dist-info/RECORD"]
    else:
        docker.image[f"{SITE}/backups-1.0.dist-info/METADATA"] = b"Metadata-Version: 2.4\n"
    with pytest.raises(contents.UnreadableError):
        verdict(monkeypatch, "xomtra-mcp", REFERENCE)


def test_a_module_that_no_record_names_is_refused(docker: Docker, refused: Any) -> None:
    docker.image[f"{SITE}/xomtra_mcp/backups.py"] = b"x = 1\n"
    docker.image[f"{SITE}/some_library/backups.py"] = b"x = 1\n"
    refused("xomtra_mcp/backups.py is not on", "some_library/backups.py is not on")


@pytest.mark.parametrize("folder", [SITE, "usr/local/lib/python3.13/site-packages"])
@pytest.mark.parametrize("name", ["backups.py", "backups.so", "backups/data"])
def test_a_file_next_to_the_packages_is_refused(
    docker: Docker, refused: Any, folder: str, name: str
) -> None:
    docker.image[f"{folder}/{name}"] = b""
    refused(f"loose code: /{folder}/{name} is not on the list")


def test_an_empty_record_is_refused(docker: Docker, refused: Any) -> None:
    docker.image[f"{SITE}/xomtra_mcp-1.0.dist-info/RECORD"] = b""
    refused("loose code: /" + SITE + "/xomtra_mcp/server.py")


@pytest.mark.parametrize("suffix", ["py", "pyc", "pyz", "pth", "egg", "whl", "zip"])
def test_loose_code_is_refused(docker: Docker, refused: Any, suffix: str) -> None:
    docker.image[f"srv/run.{suffix}"] = b""
    refused(f"loose code: /srv/run.{suffix} is not on the list")


def test_the_list_of_an_image_is_exact(docker: Docker, refused: Any) -> None:
    del docker.image["app/start.py"]
    install(docker.image, "xomtra-mcp", {"xomtra_mcp/server.py": SERVER.replace(b"httpx2", b"os")})
    refused(
        "/app/start.py is on the list and not in the image",
        "libraries: httpx2 is on the list and not in the image",
        "clients: xomtra_mcp.server: httpx2 is on the list and not in the image",
    )


# --- what a module of ours holds -------------------------------------------------------

MODULES = [
    ("import paramiko\n", "libraries: paramiko is not"),
    ("import paramiko.client as c\n", "libraries: paramiko is not"),
    ("try:\n    from paramiko import x\nexcept ImportError: ...\n", "libraries: paramiko is not"),
    ("import importlib\nimportlib.import_module('paramiko')\n", "libraries: paramiko is not"),
    ("__import__('paramiko')\n", "libraries: paramiko is not"),
    ("import importlib\nimportlib.import_module(name)\n", "libraries: <computed> is not"),
    ("import importlib\nimportlib.import_module(name=x)\n", "libraries: <computed> is not"),
    ("import socket\n", "clients: xomtra_mcp.more: socket is not"),
    ("import http.client\n", "clients: xomtra_mcp.more: http.client is not"),
    ("from http import client\n", "clients: xomtra_mcp.more: http.client is not"),
    ("from subprocess import run\n", "clients: xomtra_mcp.more: subprocess is not"),
    ("import httpx2\n", "clients: xomtra_mcp.more: httpx2 is not"),
    ("class A:\n    def f(self):\n        import sqlite3\n", "more: sqlite3 is not"),
    ("s = 'CREATE TABLE jobs (x INT)'\n", "tables: jobs is not"),
    ("s = 'create  or replace\\n table a.b.\"jobs\" as select 1'\n", "tables: jobs is not"),
    ("s = 'CREATE TABLE IF NOT EXISTS jobs(x INT)'\n", "tables: jobs is not"),
    ("s = 'CREATE TABLE a (x INT); CREATE TABLE jobs (x INT)'\n", "tables: jobs is not"),
    ("N = 'jobs'\ns = f'CREATE TABLE {db}.{N} (x INT)'\n", "tables: jobs is not"),
    ("s = f'CREATE TABLE {name} (x INT)'\n", "tables: {name} is not"),
    ("@mcp.tool\ndef restore(): ...\n", "tool in the code: restore is not"),
    ("@mcp.tool()\nasync def restore(): ...\n", "tool in the code: restore is not"),
    ("@mcp.tool(name='restore')\ndef whoami(): ...\n", "tool in the code: restore is not"),
    ("@mcp.tool('restore')\ndef whoami(): ...\n", "tool in the code: restore is not"),
    ("@mcp.tool(name=NAME)\ndef whoami(): ...\n", "tool in the code: NAME is not"),
    ("if on:\n    @mcp.tool\n    def restore(): ...\n", "tool in the code: restore is not"),
    ("mcp.tool(restore)\n", "tool() in xomtra_mcp.more is not"),
    ("mcp.tool(name='whoami')(restore)\n", "tool() in xomtra_mcp.more is not"),
    ("mcp.add_tool(restore)\n", "add_tool() in xomtra_mcp.more is not"),
    ("mcp.mount(other)\n", "mount() in xomtra_mcp.more is not"),
    ("@mcp.resource('data://x')\ndef r(): ...\n", "resource r in xomtra_mcp.more is not"),
    ("@mcp.prompt\ndef p(): ...\n", "prompt p in xomtra_mcp.more is not"),
]


@pytest.mark.parametrize(("source", "message"), MODULES)
def test_an_item_of_a_module_is_refused(
    docker: Docker, refused: Any, source: str, message: str
) -> None:
    files = {"xomtra_mcp/server.py": SERVER, "xomtra_mcp/more.py": source.encode()}
    install(docker.image, "xomtra-mcp", files)
    refused(message)


def test_an_item_counts_for_its_package(docker: Docker, refused: Any) -> None:
    """The tool, the client and the table of one package are not free for another."""
    install(docker.image, "hacore", {"hacore/lake.py": CORE, "hacore/server.py": SERVER})
    install(docker.image, "xomtra-mcp", {"xomtra_mcp/server.py": SERVER + CORE})
    refused(
        "hacore, MCP tool in the code: whoami is not",
        "hacore, libraries: httpx2 is not",
        "hacore, clients: hacore.server: httpx2 is not",
        "xomtra-mcp, tables: states is not",
        image="xomtra-addon",
    )


@pytest.mark.parametrize(
    "source", [b"def (\n", b"x = '\xff'\n", b"\x00"], ids=["syntax", "bytes", "null"]
)
def test_an_unreadable_module_is_no_pass(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, source: bytes
) -> None:
    files = {"xomtra_mcp/server.py": SERVER, "xomtra_mcp/more.py": source}
    install(docker.image, "xomtra-mcp", files)
    with pytest.raises((SyntaxError, ValueError)):
        verdict(monkeypatch, "xomtra-mcp", REFERENCE)


# --- what the server in the image answers ----------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_an_item_only_the_server_knows_is_refused(docker: Docker, refused: Any, kind: str) -> None:
    docker.answer = "CONTENTS " + json.dumps({**ANSWER, kind: [*ANSWER[kind], "restore"]})
    refused(f"MCP server, {kind}: restore is not on the list")


def test_a_server_without_a_listed_tool_is_refused(docker: Docker, refused: Any) -> None:
    docker.answer = "CONTENTS " + json.dumps({**ANSWER, "tools": []})
    refused("MCP server, tools: whoami is on the list and not in the image")


LINE = "CONTENTS " + json.dumps(ANSWER) + "\n"


@pytest.mark.parametrize(
    "answer", ["", "started\n", " " + LINE, LINE + LINE], ids=["empty", "other", "inside", "two"]
)
def test_no_single_answer_is_no_pass(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    docker.answer = answer
    with pytest.raises(contents.UnreadableError):
        verdict(monkeypatch, "xomtra-mcp", REFERENCE)


@pytest.mark.parametrize("answer", ["CONTENTS ", "CONTENTS {", "CONTENTS {}"])
def test_a_damaged_answer_is_no_pass(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    docker.answer = answer
    with pytest.raises((ValueError, KeyError)):
        verdict(monkeypatch, "xomtra-mcp", REFERENCE)


def test_an_empty_answer_is_refused(docker: Docker, refused: Any) -> None:
    docker.answer = "CONTENTS null"
    refused("MCP server: expected and not asked")


def test_an_answer_without_one_kind_is_no_pass(
    docker: Docker, monkeypatch: pytest.MonkeyPatch
) -> None:
    for kind in KINDS:
        docker.answer = "CONTENTS " + json.dumps({k: v for k, v in ANSWER.items() if k != kind})
        with pytest.raises(KeyError):
            verdict(monkeypatch, "xomtra-mcp", REFERENCE)


# --- the list --------------------------------------------------------------------------


def test_the_list_covers_every_kind_and_package() -> None:
    listed = tomllib.loads((ROOT / "scripts/ci/release_contents.toml").read_text(encoding="utf-8"))
    assert set(listed["mcp"]) == set(KINDS)
    assert {p for i in listed["images"].values() for p in i["packages"]} == set(listed["packages"])
    assert "commvault" not in json.dumps(listed).lower()
    assert "<computed>" not in json.dumps(listed)


# --- the workflows ---------------------------------------------------------------------


def workflow(name: str) -> Any:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def position(steps: list[dict[str, Any]], word: str) -> int:
    found = [i for i, step in enumerate(steps) if word in json.dumps(step)]
    assert found, word
    return found[0]


def test_the_required_jobs_cannot_skip_the_check() -> None:
    """A skipped job counts as passed for a required check; a pull request runs them all."""
    ci = workflow("ci.yml")
    triggers = ci[True]  # YAML reads the key `on` as true
    assert not triggers["pull_request"]
    assert triggers["push"] == {"branches": ["main"]}
    for job, name in (("build", "build"), ("upgrade-addon", "upgrade (add-on)")):
        assert ci["jobs"][job].get("name", job) == name
        assert not {"if", "needs", "continue-on-error", "defaults"} & set(ci["jobs"][job])


def test_the_check_reads_the_image_the_job_built() -> None:
    jobs = workflow("ci.yml")["jobs"]
    for job, images in (
        ("build", {"xomtra-mcp", "xomtra-ingest", "xomtra-caddy"}),
        ("upgrade-addon", {"xomtra-addon"}),
    ):
        steps = jobs[job]["steps"]
        check = position(steps, "release_contents.py")
        built = {s["with"]["tags"] for s in steps[:check] if "tags" in s.get("with", {})}
        assert built == {f"{image}:ci" for image in images}
        run = steps[check]["run"]
        loop = re.search(r"for image in ([^;\n]+); do", run)
        assert set(loop[1].split() if loop else re.findall(r"(\S+):ci", run)) == images
        assert ('"$image" "$image:ci"' if loop else "xomtra-addon xomtra-addon:ci") in run
        assert not [s for s in steps[check:] if "docker/build-push-action" in s.get("uses", "")]


def test_no_step_hides_the_result() -> None:
    for job in ("build", "upgrade-addon", "publish"):
        steps = workflow("ci.yml")["jobs"][job]["steps"]
        step = steps[position(steps, "release_contents.py")]
        assert not {"if", "continue-on-error", "shell"} & set(step)
        assert not re.search(r"\|\||&&|;\s*true|set \+e|\bif\b|\|", step["run"])


def test_what_is_signed_is_what_was_examined() -> None:
    publish = workflow("ci.yml")["jobs"]["publish"]
    assert not {"continue-on-error", "defaults"} & set(publish)
    assert {"build", "upgrade-addon"} <= set(publish["needs"])
    assert publish["if"] == "github.event_name == 'push'"  # no always(): needs must pass
    steps = publish["steps"]
    check, sign = position(steps, "release_contents.py"), position(steps, "cosign sign")
    assert position(steps, "Build and push") < check < sign
    digest = "${{ steps.push.outputs.digest }}"
    assert steps[check]["env"]["DIGEST"] == steps[sign]["env"]["DIGEST"] == digest
    assert '"${{ matrix.image }}" "${IMAGE}@${DIGEST}"' in steps[check]["run"]
    assert '"${IMAGE}@${DIGEST}"' in steps[sign]["run"]
    assert publish["env"]["IMAGE"] == "ghcr.io/xomtra/${{ matrix.image }}"
    assert not [s for s in steps[sign:] if "if" in s]
    for entry in publish["strategy"]["matrix"]["include"]:
        # Each architecture on its own runner: the script examines what the runner pulls.
        arm = entry["platform"] == "linux/arm64"
        assert arm == entry["runner"].endswith("-arm") == entry["image"].endswith("-aarch64")


def test_only_the_examined_job_publishes_a_new_image() -> None:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for name, job in workflow(path.name)["jobs"].items():
            for step in job.get("steps", []):
                text = json.dumps(step)
                pushes = "docker push" in text or "--push" in text
                pushes |= step.get("with", {}).get("push") not in (None, False)
                pushes |= bool(re.search(r"type=(registry|image)|push=true", text))
                assert not pushes or (path.name, name) == ("ci.yml", "publish"), step


def test_a_release_takes_signed_images_only() -> None:
    steps = workflow("release.yml")["jobs"]["release"]["steps"]
    verify = position(steps, "verify-signature.sh")
    assert verify < position(steps, "imagetools create")
    assert not {"if", "continue-on-error"} & set(steps[verify])
    assert not re.search(r"verify-signature\.sh[^\n]*\|\|", steps[verify]["run"])


# --- the risk evidence of a release pull request ----------------------------------------


def risk(line: str, branch: str = "release-0.17.0") -> list[str]:
    body = f"## Risk evidence\n\n{line}\n"
    found: list[str] = rules.risk_rules({"head": {"ref": branch}}, body)
    return found


RUN, PULL = f"{REPO}/actions/runs/123", f"{REPO}/pull/456"
NONE = "Risk evidence: no code of phases M3, M4, M5 or M7 since v0.16.0"


def test_the_complete_evidence_passes() -> None:
    assert risk(f"Risk evidence: {SHA} · {RUN} · {PULL}") == []
    assert risk(NONE) == []


@pytest.mark.parametrize(
    "line",
    [
        f"Risk evidence: {RUN} · {PULL}",
        f"Risk evidence: {REPO}/commit/{SHA} · {RUN} · {PULL}",  # a link is not the commit
        f"Risk evidence: {SHA}0 · {RUN} · {PULL}",
        f"Risk evidence: {SHA} · {PULL}",
        f"Risk evidence: {SHA} · {RUN}",
        f"Risk evidence: {SHA} · {RUN} · https://example.org/pull/456",
        f"Risk evidence: {SHA}\n{RUN}\n{PULL}",
        f"See Risk evidence: {SHA} · {RUN} · {PULL}",
        f"Risk evidence: <!-- {SHA} · {RUN} · {PULL} -->",
        f"<!--\nRisk evidence: {SHA} · {RUN} · {PULL}\n-->",
        f"{NONE}\n{NONE}",
        "Risk evidence: no code of phases M3, M4 or M5 since v0.16.0",
        "Risk evidence: no code of phases M3, M4, M5 or M7 since the last release",
        "Risk evidence: some " + NONE.removeprefix("Risk evidence: "),
    ],
)
def test_other_evidence_fails(line: str) -> None:
    assert risk(line)


@pytest.mark.parametrize("branch", ["release-0.17.0", "release-1.0.0", "release-0.17.0-rc.1"])
def test_every_release_branch_needs_it(branch: str) -> None:
    assert risk("Risk evidence: not a release", branch)


@pytest.mark.parametrize("branch", ["Release-0.17.0", "release-0.17", "claude/release", ""])
def test_a_release_under_another_branch_name_fails_too(branch: str) -> None:
    """It writes the changelog, which only a release branch may."""
    body = "Review rounds: 0\n\nRisk evidence: not a release\n"
    pr = {"head": {"ref": branch}, "labels": [{"name": "infra"}], "body": body}
    files = [{"filename": "CHANGELOG.md", "additions": 9, "deletions": 0}]
    assert any("written by the release only" in e for e in rules.check(pr, files)[0])
