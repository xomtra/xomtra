"""Independent negative tests of the check of the published images (ADR 144 points 3 and 8).

Written by a session other than the author of PR #356. The author's tests plant items in
the real packages; these run the script from its command line over small image archives
with a stand-in for ``docker``, and look at what must end in a refusal: an image, a list or
an answer of the server that is damaged, empty or incomplete, and a workflow that would
publish without the check. ``mutate_release_contents.py`` next to this file plants
deliberate errors in the script and the workflow; every one has to fail here.
"""

import hashlib
import importlib.util
import io
import json
import marshal
import py_compile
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
[rdbms]
files = ["/etc/init.d/postgresql", "/var/lib/dpkg/status"]
[images.xomtra-mcp]
packages = ["xomtra-mcp"]
loose = ["/app/start.py", "/opt/tools/*"]
[images.xomtra-addon]
packages = ["hacore", "xomtra-mcp"]
loose = ["/app/start.py", "/opt/tools/*"]
[images.xomtra-caddy]
packages = []
loose = []
[packages.hacore]
files = ["hacore/lake.py"]
requires = []
libraries = []
clients = []
tables = ["states"]
registrations = []
[packages.xomtra-mcp]
files = ["xomtra_mcp/more.py", "xomtra_mcp/more.sql", "xomtra_mcp/server.py"]
requires = ["some-library"]
libraries = ["httpx2"]
clients = ["xomtra_mcp.server: httpx2"]
tables = []
registrations = []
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


def server(more: bytes = b"", sql: bytes = b"") -> Image:
    """The files of the package with the MCP server; all of them are on the list."""
    return {
        "xomtra_mcp/server.py": SERVER,
        "xomtra_mcp/more.py": more,
        "xomtra_mcp/more.sql": sql,
    }


def install(
    image: Image, name: str, files: Image, folder: str = SITE, requires: str = "Some.Library>=1"
) -> None:
    info = f"{name.replace('-', '_')}-1.0.dist-info"
    image |= {f"{folder}/{path}": data for path, data in files.items()}
    image[f"{folder}/{info}/METADATA"] = (
        f"Metadata-Version: 2.4\nName: {name}\n"
        + (f"Requires-Dist: {requires}\n" if name == "xomtra-mcp" else "")
    ).encode()
    rows = [*files, f"{info}/METADATA", f"{info}/RECORD"]
    image[f"{folder}/{info}/RECORD"] = "".join(f"{r},,\n" for r in rows).encode()


class Docker:
    """The commands of docker the script uses."""

    def __init__(self) -> None:
        self.image: Image = {"app/start.py": b"", "opt/tools/a": b"", "etc/hostname": b"x\n"}
        install(self.image, "xomtra-mcp", server())
        install(self.image, "some-library", {"some_library/__init__.py": b"import socket\n"})
        self.links: list[tuple[str, str]] = []  # hard links: name, target
        self.symlinks: list[tuple[str, str]] = []
        self.folders: list[str] = []
        self.settings = "[]"
        self.archive: bytes | None = None
        self.answer: str | None = "CONTENTS " + json.dumps(ANSWER) + "\n"
        self.fail = ""
        self.calls: list[tuple[str, ...]] = []
        self.folder = Path()
        self.bytecode: str | None = None  # an answer in place of the real one

    def with_core(self) -> None:
        install(self.image, "hacore", {"hacore/lake.py": CORE})

    def packed(self) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for name in ("app", *self.folders):
                folder = tarfile.TarInfo(name)
                folder.type = tarfile.DIRTYPE
                tar.addfile(folder)
            for name, data in self.image.items():
                member = tarfile.TarInfo(name)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
            for kind, links in ((tarfile.LNKTYPE, self.links), (tarfile.SYMTYPE, self.symlinks)):
                for name, target in links:
                    member = tarfile.TarInfo(name)
                    member.type, member.linkname = kind, target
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
        if verb == "run" and contents.BYTECODE in command:
            return subprocess.CompletedProcess(command, 0, stdout=self.compare(command, options))
        out = {
            "create": "container1\n",
            "run": self.answer or "",
            "image": self.settings,
        }.get(verb, "")
        return subprocess.CompletedProcess(command, 0, stdout=out)

    def compare(self, command: list[str], options: dict[str, Any]) -> str:
        """The program really runs, over the files of the image under a folder."""
        if self.bytecode is not None:
            return self.bytecode
        pairs = json.loads(options["input"])
        for path in {p for pair in pairs for p in pair}:
            target = self.folder / path[1:]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.image[path[1:]])
        moved = json.dumps([[f"{self.folder}{p}" for p in pair] for pair in pairs])
        python = command[command.index(REFERENCE) + 1 :]
        done = REAL_RUN([sys.executable, *python], input=moved, text=True, stdout=-1, check=True)
        return done.stdout.replace(str(self.folder), "")


REAL_RUN = subprocess.run


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Docker:
    fake = Docker()
    fake.folder = tmp_path / "image"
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


# --- compiled files ----------------------------------------------------------------------

SOURCE = b"def f(x):\n    assert x\n    return (1, 'a', x.name)\n"
MORE = f"{SITE}/xomtra_mcp/more.py"
OTHER = {
    "a call": SOURCE + b"f(0)\n",
    "a number": SOURCE.replace(b"1", b"2"),
    "a type": SOURCE.replace(b"1", b"True"),
    "a type of number": SOURCE.replace(b"1", b"1.0"),
    "a text": SOURCE.replace(b"'a'", b"'b'"),
    "a kind of text": SOURCE.replace(b"'a'", b"b'a'"),
    "an attribute": SOURCE.replace(b"name", b"kind"),
    "an argument": SOURCE.replace(b"f(x)", b"f(x, y=0)"),
    "nothing at all": b"",
}


def cached(source: str, level: str = "") -> str:
    folder, _, name = source.rpartition("/")
    return f"{folder}/__pycache__/{name.removesuffix('.py')}.cpython-313{level}.pyc"


def pyc(folder: Path, source: bytes, level: int = 0, mode: str = "CHECKED_HASH") -> bytes:
    text = folder / "compiled.py"
    text.write_bytes(source)
    py_compile.compile(
        str(text),
        cfile=str(folder / "compiled.pyc"),
        doraise=True,
        optimize=level,
        invalidation_mode=py_compile.PycInvalidationMode[mode],
    )
    return (folder / "compiled.pyc").read_bytes()


LEVELS = [("", 0), (".opt-1", 1), (".opt-2", 2)]


@pytest.mark.parametrize("mode", ["CHECKED_HASH", "UNCHECKED_HASH", "TIMESTAMP"])
def test_compiled_files_of_their_source_pass(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    """The baseline: every level, for a module and for a listed loose file."""
    for path in (MORE, "app/start.py"):
        docker.image[path] = SOURCE
        for name, level in LEVELS:
            docker.image[cached(path, name)] = pyc(tmp_path, SOURCE, level, mode)
    assert verdict(monkeypatch, "xomtra-mcp", REFERENCE) == 0
    asked = [call for call in docker.calls if contents.BYTECODE in call]
    assert len(asked) == 1
    options = asked[0][: asked[0].index(REFERENCE)]
    assert "--interactive" in options  # without it the program gets no list
    assert options[options.index("--network") + 1] == "none"
    # Nothing of the image is loaded before the program: no .pth, no variables.
    assert asked[0][asked[0].index(REFERENCE) + 1 :][:3] == ("-I", "-S", "-c")


@pytest.mark.parametrize("path", [MORE, "app/start.py"])
@pytest.mark.parametrize("other", OTHER)
def test_a_compiled_file_of_another_source_is_refused(
    docker: Docker, refused: Any, tmp_path: Path, other: str, path: str
) -> None:
    docker.image[path] = SOURCE
    for name, level in LEVELS:
        # Python loads this kind without a look at the source.
        docker.image[cached(path, name)] = pyc(tmp_path, OTHER[other], level, "UNCHECKED_HASH")
    refused(*(f"/{cached(path, name)}: compiled from another source" for name, _ in LEVELS))


def test_a_compiled_file_of_another_level_is_refused(
    docker: Docker, refused: Any, tmp_path: Path
) -> None:
    """Without the assert the module does less than its source says."""
    docker.image[MORE] = SOURCE
    docker.image[cached(MORE)] = pyc(tmp_path, SOURCE, 1)
    docker.image[cached(MORE, ".opt-1")] = pyc(tmp_path, SOURCE, 0)
    refused(
        f"/{cached(MORE)}: compiled from another source",
        f"/{cached(MORE, '.opt-1')}: compiled from another source",
    )


def test_one_wrong_compiled_file_of_several_is_refused(
    docker: Docker, refused: Any, tmp_path: Path
) -> None:
    server_file = f"{SITE}/xomtra_mcp/server.py"
    docker.image[MORE] = SOURCE
    docker.image[cached(MORE)] = pyc(tmp_path, OTHER["a call"])
    docker.image[cached(server_file)] = pyc(tmp_path, docker.image[server_file])
    refused(f"/{cached(MORE)}: compiled from another source")


def test_a_compiled_file_for_another_python_is_refused(
    docker: Docker, refused: Any, tmp_path: Path
) -> None:
    docker.image[MORE] = SOURCE
    docker.image[cached(MORE)] = b"\0\0\r\n" + pyc(tmp_path, SOURCE)[4:]
    docker.image[cached(MORE, ".opt-1")] = b""
    refused(
        f"/{cached(MORE)}: compiled from another source",
        f"/{cached(MORE, '.opt-1')}: compiled from another source",
    )


@pytest.mark.parametrize("cut", [16, 40])
def test_a_damaged_compiled_file_is_no_pass(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cut: int
) -> None:
    docker.image[MORE] = SOURCE
    docker.image[cached(MORE)] = pyc(tmp_path, SOURCE)[:cut]
    with pytest.raises(subprocess.CalledProcessError):
        verdict(monkeypatch, "xomtra-mcp", REFERENCE)


def test_a_compiled_file_that_holds_no_code_is_refused(
    docker: Docker, refused: Any, tmp_path: Path
) -> None:
    docker.image[MORE] = SOURCE
    docker.image[cached(MORE)] = pyc(tmp_path, SOURCE)[:16] + marshal.dumps("text")
    refused(f"/{cached(MORE)}: compiled from another source")


@pytest.mark.parametrize(
    "path",
    [
        cached(f"{SITE}/xomtra_mcp/gone.py"),  # its source is not there
        cached(MORE, ".opt-12"),
        cached(MORE).replace("cpython", "pypy"),
        f"{SITE}/xomtra_mcp/more.pyc",  # Python loads this one without a source
        cached("app/other.py"),
    ],
)
def test_a_compiled_file_without_its_source_is_refused(
    docker: Docker, refused: Any, tmp_path: Path, path: str
) -> None:
    docker.image[path] = pyc(tmp_path, SOURCE)
    refused(f"loose file: /{path} is not on the list")


@pytest.mark.parametrize(
    "answer", ["", "BYTECODE []\nBYTECODE []\n", "CONTENTS {}\n", " BYTECODE []\n"]
)
def test_no_single_answer_about_compiled_files_is_no_pass(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: str
) -> None:
    docker.image[MORE] = SOURCE
    docker.image[cached(MORE)] = pyc(tmp_path, SOURCE)
    docker.bytecode = answer
    with pytest.raises(contents.UnreadableError):
        verdict(monkeypatch, "xomtra-mcp", REFERENCE)


# --- the connector rdbms (ADR 156 point 9) --------------------------------------------------

WORD = b"XOMTRA_SOURCES=ha,Rdbms\n"
DPKG = "var/lib/dpkg/info/base-files.list"


@pytest.mark.parametrize("name", ["rdbms", "RDBMS", "CommVault"])
@pytest.mark.parametrize(
    "config",
    [
        {"Env": ["PATH=/usr/bin", "XOMTRA_SOURCES=ha,NAME"]},
        {"Env": ["NAME_DSN=host=db"]},
        {"Labels": {"org.opencontainers.image.description": "xomtra with NAME"}},
        {"Labels": {"io.NAME.enabled": "false"}},
        {"Entrypoint": ["python", "-m", "NAME"]},
        {"Cmd": ["--source=NAME"]},
        {"Healthcheck": {"Test": ["CMD", "python", "-m", "NAME.health"]}},
        {"WorkingDir": "/opt/NAME"},
        {"Volumes": {"/var/lib/NAME": {}}},
        {"User": "NAME"},
        {"OnBuild": ["COPY NAME /app"]},
    ],
)
def test_the_settings_of_the_image_do_not_name_a_connector(
    docker: Docker, refused: Any, config: dict[str, Any], name: str
) -> None:
    docker.settings = json.dumps([{"Config": config}]).replace("NAME", name)
    refused("the settings of the image name what is forbidden")


def test_the_settings_of_every_image_are_searched(docker: Docker, refused: Any) -> None:
    """Also of an image without a package of ours."""
    docker.settings = '[{"Config": {"Labels": {"more": "rdbms"}}}]'
    docker.image = {}
    install(docker.image, "some-library", {"some_library/__init__.py": b""})
    refused("the settings of the image name what is forbidden", image="xomtra-caddy")


@pytest.mark.parametrize(
    "path",
    [
        f"{SITE}/rdbms/__init__.py",
        f"{SITE}/xomtra_rdbms-1.0.dist-info/METADATA.txt",
        f"{SITE}/some_library/Rdbms.py",  # of a library too
        "opt/tools/rdbms",
        "etc/xomtra/rdbms.yaml",
        "usr/share/doc/rdbms/copyright",
        f"{DPKG.replace('base-files', 'rdbms')}",
    ],
)
def test_the_connector_fails_in_every_path(docker: Docker, refused: Any, path: str) -> None:
    docker.image[path] = b""
    docker.image[DPKG] = f"/{path}\n".encode()
    refused(f"/{path}: forbidden in a release")


@pytest.mark.parametrize(
    "path",
    [
        MORE,
        f"{SITE}/xomtra_mcp/more.sql",
        f"{SITE}/xomtra_mcp-1.0.dist-info/METADATA",
        "app/start.py",
        "opt/tools/a",
        "etc/hostname",
        "usr/local/lib/python3.13/json/more.py",
    ],
)
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-32"])
def test_the_connector_fails_in_files_of_ours_and_of_nobody(
    docker: Docker, refused: Any, path: str, encoding: str
) -> None:
    if path.startswith(SITE):
        encoding = "utf-8"  # Python and the lists do not read the others
    docker.image[path] = docker.image.get(path, b"") + "\n# source: rdbms\n".encode(encoding)
    refused(f"/{path}: names what is forbidden")


def test_a_compiled_file_of_ours_does_not_name_the_connector(
    docker: Docker, refused: Any, tmp_path: Path
) -> None:
    docker.image[MORE] = SOURCE
    docker.image[cached(MORE)] = pyc(tmp_path, SOURCE + b"NAME = 'rdbms'\n")
    refused(f"/{cached(MORE)}: names what is forbidden")


def debian(image: Image, path: str, content: bytes, *, setting: bool = False) -> None:
    """A file as its package brings it, in the records of dpkg."""
    checksum = hashlib.md5(content, usedforsecurity=False).hexdigest()
    records = {DPKG: f"/{path}\n"}
    if setting:
        records["var/lib/dpkg/status"] = f"Package: tool\nConffiles:\n /{path} {checksum}\n"
    else:
        records[DPKG.replace(".list", ".md5sums")] = f"{checksum}  {path}\n"
    for name, text in records.items():
        image[name] = image.get(name, b"") + text.encode()
    image[path] = content


@pytest.mark.parametrize("setting", [True, False])
@pytest.mark.parametrize("path", ["etc/environment", "etc/default/cron", "usr/bin/tool"])
def test_a_changed_file_of_the_distribution_does_not_name_the_connector(
    docker: Docker, refused: Any, path: str, setting: bool
) -> None:
    """Our build writes over files of the distribution: the name of the file is no proof."""
    debian(docker.image, path, b"# an RDBMS\n", setting=setting)
    docker.image[path] += WORD
    refused(f"/{path}: names what is forbidden")


def test_the_checksum_of_another_file_is_no_proof(docker: Docker, refused: Any) -> None:
    debian(docker.image, "usr/share/doc/tool/copyright", WORD)
    docker.image["etc/environment"] = WORD
    docker.image[DPKG] += b"/etc/environment\n"
    refused("/etc/environment: names what is forbidden")


@pytest.mark.parametrize(
    "path", ["var/lib/dpkg/sources.conf", "var/lib/dpkg/info/run.sh", "var/lib/dpkg/status.d/a"]
)
def test_only_the_records_of_the_distribution_may_use_the_word(
    docker: Docker, refused: Any, path: str
) -> None:
    docker.image[path] = WORD
    refused(f"/{path}: names what is forbidden")


@pytest.mark.parametrize("path", ["etc/xomtra/sources.yaml", "usr/lib/libtool.so"])
@pytest.mark.parametrize("setting", [True, False])
def test_a_planted_record_of_the_distribution_is_no_proof(
    docker: Docker, refused: Any, path: str, setting: bool
) -> None:
    """Whoever writes the file can write its checksum: only the list counts."""
    debian(docker.image, path, WORD, setting=setting)
    refused(f"/{path}: names what is forbidden")


def test_a_library_does_not_speak_for_a_folder_of_ours(docker: Docker, refused: Any) -> None:
    record = f"{SITE}/some_library-1.0.dist-info/RECORD"
    docker.image[record] += b"xomtra_mcp/extra.py,,\n"
    docker.image[f"{SITE}/xomtra_mcp/extra.py"] = WORD
    refused(f"/{SITE}/xomtra_mcp/extra.py: names what is forbidden")


def test_a_library_does_not_start_the_connector(docker: Docker, refused: Any) -> None:
    """Python runs a .pth at its start."""
    docker.image[f"{SITE}/some_library-1.0.dist-info/RECORD"] += b"zz.pth,,\n"
    docker.image[f"{SITE}/zz.pth"] = b"import rdbms\n"
    refused(f"/{SITE}/zz.pth: names what is forbidden")


@pytest.mark.parametrize("name", ["r_dbms", "R-DBMS", "r dbms", "xomtra.r.dbms"])
def test_the_connector_fails_with_a_separator(docker: Docker, refused: Any, name: str) -> None:
    docker.image["app/start.py"] = f"SOURCE = '{name}'\n".encode()
    refused("/app/start.py: names what is forbidden")


def test_a_word_that_ends_in_r_before_dbms_is_another_one(
    docker: Docker, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker.image["app/start.py"] = b"# for DBMS and other_dbms\n"
    assert verdict(monkeypatch, "xomtra-mcp", REFERENCE) == 0


def test_a_library_speaks_only_for_its_own_place(docker: Docker, refused: Any) -> None:
    """The record of a library names a file outside of the packages."""
    record = f"{SITE}/some_library-1.0.dist-info/RECORD"
    docker.image[record] += b"../../../../../etc/xomtra/sources.yaml,,\n"
    docker.image["etc/xomtra/sources.yaml"] = WORD
    refused("/etc/xomtra/sources.yaml: names what is forbidden")


def test_the_word_in_texts_of_others_passes(
    docker: Docker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The baseline, with what real images hold: also compiled libraries, whose files no
    RECORD names."""
    library = f"{SITE}/some_library/__init__.py"
    docker.image[library] = docker.image[cached(library)] = b"# any RDBMS\n"
    docker.image[cached(library, ".opt-1")] = b"# any RDBMS\n"
    # The start script of PostgreSQL in Debian names it.
    debian(docker.image, "etc/init.d/postgresql", b"#!/bin/sh\n# RDBMS server\n", setting=True)
    docker.image["var/lib/dpkg/status"] += b"Description: an RDBMS\n"
    assert verdict(monkeypatch, "xomtra-mcp", REFERENCE) == 0


def test_a_library_does_not_name_the_other_connector(docker: Docker, refused: Any) -> None:
    """The exception is for one word only."""
    library = f"{SITE}/some_library/__init__.py"
    docker.image[library] = b"# commvault\n"
    docker.image["var/lib/dpkg/status"] = b"commvault\n"
    refused(f"/{library}: names what is forbidden", "/var/lib/dpkg/status: names what is")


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
    assert calls["image"] == ("image", "inspect", REFERENCE)


@pytest.mark.parametrize("command", ["create", "export", "image", "run"])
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


def test_a_link_in_a_package_is_no_pass(docker: Docker, monkeypatch: pytest.MonkeyPatch) -> None:
    del docker.image[f"{SITE}/xomtra_mcp/more.py"]
    docker.image["opt/tools/a"] = b"import paramiko\n"
    docker.symlinks = [(f"{SITE}/xomtra_mcp/more.py", "/opt/tools/a")]
    with pytest.raises(contents.UnreadableError):
        verdict(monkeypatch, "xomtra-mcp", REFERENCE)


def test_a_link_outside_the_packages_is_a_file(docker: Docker, refused: Any) -> None:
    docker.symlinks = [("srv/a", "/opt/tools/a"), ("opt/tools/b", "/x/commvault")]
    refused("loose file: /srv/a is not on the list", "/opt/tools/b: names what is forbidden")


def test_the_settings_of_the_image_are_searched(docker: Docker, refused: Any) -> None:
    docker.settings = '[{"Config": {"Env": ["XOMTRA_SOURCES=ha,CommVault"]}}]'
    refused("the settings of the image name what is forbidden")


@pytest.mark.parametrize("name", ["xomtra-new", "xomtra-addon-riscv64", "xomtra-mcp-amd64", ""])
def test_an_image_without_a_list_is_refused(docker: Docker, refused: Any, name: str) -> None:
    docker.with_core()
    refused("is not on the list", image=name)


@pytest.mark.parametrize("args", [(), ("xomtra-mcp",), ("xomtra-mcp", "a", "b")])
def test_other_arguments_are_no_pass(
    docker: Docker, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    with pytest.raises(SystemExit, match="usage"):
        verdict(monkeypatch, *args)


@pytest.mark.parametrize("wrong", [0, 1, 2])
def test_one_wrong_image_of_several_is_no_pass(
    docker: Docker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wrong: int,
) -> None:
    names = ["xomtra-mcp"] * 3
    args = [x for name in names for x in (name, REFERENCE)]
    assert verdict(monkeypatch, *args) == 0
    args[2 * wrong] = "xomtra-new"
    capsys.readouterr()
    assert verdict(monkeypatch, *args) == 1
    assert capsys.readouterr().out.count("contents as listed") == 2  # the others are examined


# --- the forbidden package -------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["commvault", "CommVault", "comm-vault", "xomtra-commvault", "cvpysdk"]
)
def test_the_forbidden_package_fails_when_the_list_allows_it(
    docker: Docker, refused: Any, name: str
) -> None:
    """A pull request that changes the list together with the image."""
    module = name.lower().replace("-", "_")
    install(docker.image, name, {f"{module}/__init__.py": b""})
    listed = LIST.replace(
        'packages = ["xomtra-mcp"]', f'packages = ["{name.lower()}","xomtra-mcp"]'
    )
    kinds = ["requires", "libraries", "clients", "tables", "registrations"]
    listed += f'[packages.{name.lower()}]\nfiles = ["{module}/__init__.py"]\n'
    listed += "".join(f"{kind} = []\n" for kind in kinds)
    contents.LIST.write_text(listed, encoding="utf-8")
    refused("forbidden in a release")


def test_the_forbidden_package_fails_as_a_library_of_the_lock(docker: Docker, refused: Any) -> None:
    lock = contents.ROOT / "uv.lock"
    lock.write_text(LOCK.replace("Some.Library", "cvpysdk"), encoding="utf-8")
    install(docker.image, "cvpysdk", {"cvpysdk/__init__.py": b""})
    refused("cvpysdk/__init__.py: forbidden in a release")


@pytest.mark.parametrize(
    "path",
    ["usr/lib/commvault/agent", "var/lib/CommVault/x", "app/duckdb_extensions/commvault.ext"],
)
def test_the_forbidden_name_fails_in_every_path(docker: Docker, refused: Any, path: str) -> None:
    docker.image[path] = b""
    refused(f"/{path}: forbidden in a release")


def test_the_forbidden_name_fails_in_every_file_of_ours(docker: Docker, refused: Any) -> None:
    docker.image["etc/xomtra.yaml"] = b"\xff\xfe source: COMMVAULT\n"
    docker.image["usr/local/lib/xomtra/start.sh"] = b"exec python -m commvault\n"
    docker.image["usr/local/bin/sync"] = b"exec python -m x --source commvault\n"
    docker.image["usr/share/x/agent"] = docker.image["var/lib/dpkg/info/x.list"] = b"Comm Vault\n"
    docker.image[f"{SITE}/some_library/__init__.py"] = b"NAME = 'commvault'\n"
    install(docker.image, "xomtra-mcp", server(sql=b"-- comm_vault: off\n"))
    refused(
        "/etc/xomtra.yaml: names what",
        "/usr/local/lib/xomtra/start.sh: names what",
        "/usr/local/bin/sync: names what",
        "/usr/share/x/agent: names what",
        "/var/lib/dpkg/info/x.list: names what",
        "some_library/__init__.py: names what",
        "xomtra_mcp/more.sql: names what",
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
    refused(f"loose file: /{folder}/{name} is not on the list")


def test_an_empty_record_is_refused(docker: Docker, refused: Any) -> None:
    docker.image[f"{SITE}/xomtra_mcp-1.0.dist-info/RECORD"] = b""
    refused("loose file: /" + SITE + "/xomtra_mcp/server.py")


@pytest.mark.parametrize(
    "path",
    [
        "srv/run.py",
        "srv/__pycache__/run.cpython-313.pyc",
        "srv/run.zip",
        "srv/run.tar.gz",
        "app/collect",
        "app/start.py.bak",
        "opt/agent",
        "opt/client.js",
        "usr/bin/agent",
        "usr/lib/agent/run",
        "usr/local/bin/sync",
        "usr/local/lib/xomtra/run.sh",
        "usr/share/agent/run",
        "var/lib/agent/run",
        "etc/s6-overlay/s6-rc.d/collect/run",
        "etc/cron.d/collect",
        f"{SITE}/xomtra.pth",
    ],
)
def test_a_loose_file_is_refused(docker: Docker, refused: Any, path: str) -> None:
    docker.image[path] = b""
    refused(f"loose file: /{path} is not on the list")


def test_only_the_files_a_distribution_names_are_its_own(docker: Docker, refused: Any) -> None:
    docker.image["var/lib/dpkg/info/tar.list"] = b"/.\n/usr\n/usr/bin\n/usr/bin/tar\n"
    docker.image["lib/apk/db/installed"] = b"P:busybox\nF:sbin\nR:sync\nF:usr/share/x\nR:data\n"
    names = ("usr/bin/tar", "bin/tar", "sbin/sync", "usr/share/x/data")
    docker.image |= dict.fromkeys(
        (*names, "usr/bin/tar2", "usr/bin/sync", "usr/share/x/other"), b""
    )
    refused("/usr/bin/tar2 is not", "/usr/bin/sync is not", "/usr/share/x/other is not")
    lines = contents.scan(docker.image, docker.image.__getitem__, LOCK)[1][""]["loose"]
    assert not {f"/{name}" for name in names} & lines


PYTHON = "usr/local/lib/python3.13"


@pytest.mark.parametrize(
    ("path", "content"),
    [
        (f"{PYTHON}/sitecustomize.py", b""),
        (f"{PYTHON}/usercustomize.py", b""),
        (f"{PYTHON}/backups/__init__.py", b""),
        (f"{PYTHON}/__pycache__/backups.cpython-313.pyc", b""),
        (f"{PYTHON}/json2.py", b""),
        (f"{PYTHON}/lib-dynload/backups.cpython-313-x86_64-linux-gnu.so", b""),
        (f"{PYTHON}/lib-dynload/__hello__.py", b""),
        (f"{PYTHON}/lib-dynload/__hello__.cpython-313-x86_64-linux-gnu.so", b""),
        ("usr/local/bin/python-sync", b""),
        ("usr/local/bin/python3.13-sync", b""),
        ("usr/local/lib/libpython-sync.so", b""),
        ("etc/collect.py", b""),
        ("etc/collect.sh", b""),
        ("etc/collect", b"#!/bin/sh\n"),
        ("etc/rc2.d/S01collect", b"#!/bin/sh\n"),
        ("etc/ssl/collect", b"\x7fELF\x02"),
        ("root/.collect", b"#!/bin/sh\n"),
        ("var/cache/collect.pth", b""),
        ("var/log/collect.so.1", b""),
        ("var/spool/collect.js", b""),
        ("usr/share/man/man1/collect.1", b"\x7fELF\x02"),
        ("var/lib/dpkg/collect", b"#!/bin/sh\n"),
        ("var/lib/postgresql/17/main/collect", b"\x00asm\x01"),
    ],
)
def test_code_where_the_system_writes_is_refused(
    docker: Docker, refused: Any, path: str, content: bytes
) -> None:
    docker.image[path] = content
    refused(f"loose file: /{path} is not on the list")


def test_settings_and_records_of_the_system_are_no_loose_files(
    docker: Docker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The baseline of the refusals above: the same places without code."""
    names = ("etc/collect", "etc/ssl/collect", "root/.collect", "usr/share/man/man1/collect.1")
    docker.image |= dict.fromkeys((*names, "var/cache/collect", "var/log/collect"), b"text #!\n")
    docker.image[f"{PYTHON}/json/__init__.py"] = docker.image["usr/local/bin/python3"] = b"#!"
    docker.image["var/lib/dpkg/info/tar.postinst"] = b"#!/bin/sh\n"
    assert verdict(monkeypatch, "xomtra-mcp", REFERENCE) == 0


@pytest.mark.parametrize(
    "name", ["backups.py", "backups.sql", "backups.pyc", "backups.so", "data.zip", "a/b.yaml"]
)
def test_a_new_file_of_a_package_is_refused(docker: Docker, refused: Any, name: str) -> None:
    install(docker.image, "xomtra-mcp", {**server(), f"xomtra_mcp/{name}": b""})
    refused(f"files: xomtra_mcp/{name} is not on the list")


def test_a_new_dependency_is_refused(docker: Docker, refused: Any) -> None:
    install(docker.image, "xomtra-mcp", server(), requires="Backup_Plugin[http]>=1; extra == 'x'")
    refused("requires: backup-plugin is not", "requires: some-library is on the list and not in")


def test_a_pattern_covers_only_its_own_paths(docker: Docker, refused: Any) -> None:
    docker.image["opt/tool"] = docker.image["srv/opt/tools/a"] = b""
    refused("/opt/tool is not on the list", "/srv/opt/tools/a is not on the list")


def test_a_pattern_without_a_file_is_refused(docker: Docker, refused: Any) -> None:
    del docker.image["opt/tools/a"]
    refused("loose file: /opt/tools/* is on the list and not in the image")


def test_the_list_of_an_image_is_exact(docker: Docker, refused: Any) -> None:
    del docker.image["app/start.py"]
    files = server()
    files["xomtra_mcp/server.py"] = SERVER.replace(b"httpx2", b"os")
    del files["xomtra_mcp/more.sql"]
    install(docker.image, "xomtra-mcp", files)
    refused(
        "/app/start.py is on the list and not in the image",
        "files: xomtra_mcp/more.sql is on the list and not in the image",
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
    (
        "import importlib\nimportlib.import_module(name)\n",
        "libraries: xomtra_mcp.more: <computed> is not",
    ),
    (
        "import importlib\nimportlib.import_module(name=x)\n",
        "libraries: xomtra_mcp.more: <computed> is not",
    ),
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
    ("s = f'CREATE TABLE {name} (x INT)'\n", "tables: xomtra_mcp.more: {name} is not"),
    ("@mcp.tool\ndef restore(): ...\n", "tool in the code: restore is not"),
    ("@mcp.tool()\nasync def restore(): ...\n", "tool in the code: restore is not"),
    ("@mcp.tool(name='restore')\ndef whoami(): ...\n", "tool in the code: restore is not"),
    ("@mcp.tool('restore')\ndef whoami(): ...\n", "tool in the code: restore is not"),
    ("@mcp.tool(name=NAME)\ndef whoami(): ...\n", "tool in the code: NAME is not"),
    ("if on:\n    @mcp.tool\n    def restore(): ...\n", "tool in the code: restore is not"),
    ("mcp.tool(restore)\n", "registrations: xomtra_mcp.more: tool is not"),
    ("mcp.tool(name='whoami')(restore)\n", "registrations: xomtra_mcp.more: tool is not"),
    ("reg = mcp.tool\nif on:\n    reg(restore)\n", "registrations: xomtra_mcp.more: tool is not"),
    ("t = mcp.tool\n@t\ndef restore(): ...\n", "registrations: xomtra_mcp.more: tool is not"),
    ("getattr(mcp, 'tool')(restore)\n", "registrations: xomtra_mcp.more: tool is not"),
    ("partial(mcp.tool, name='x')(restore)\n", "registrations: xomtra_mcp.more: tool is not"),
    ("mcp.add_tool(restore)\n", "registrations: xomtra_mcp.more: add_tool is not"),
    ("list(map(mcp.add_tool, TOOLS))\n", "registrations: xomtra_mcp.more: add_tool is not"),
    ("mcp.mount(other)\n", "registrations: xomtra_mcp.more: mount is not"),
    ("mcp.add_middleware(More())\n", "registrations: xomtra_mcp.more: add_middleware is not"),
    ("mcp.add_transform(More())\n", "registrations: xomtra_mcp.more: add_transform is not"),
    ("FastMCP('x', tools=[restore])\n", "registrations: xomtra_mcp.more: FastMCP(tools) is not"),
    ("FastMCP('x', providers=[p])\n", "registrations: xomtra_mcp.more: FastMCP(providers) is not"),
    ("FastMCP(**options)\n", "registrations: xomtra_mcp.more: FastMCP(**) is not"),
    ("from fastmcp.tools import tool as t\n", "registrations: xomtra_mcp.more: tool is not"),
    (
        "@mcp.resource('data://x')\ndef r(): ...\n",
        "registrations: xomtra_mcp.more: resource is not",
    ),
    ("@mcp.prompt\ndef p(): ...\n", "registrations: xomtra_mcp.more: prompt is not"),
    (
        "import asyncio\nasyncio.open_connection('h', 443)\n",
        "clients: xomtra_mcp.more: open_connection is not",
    ),
    ("import os\nos.popen('x')\n", "clients: xomtra_mcp.more: popen is not"),
    ("import os\nos.system('x')\n", "clients: xomtra_mcp.more: system is not"),
    (
        "import urllib\nurllib.request.urlopen(x)\n",
        "clients: xomtra_mcp.more: urllib.request is not",
    ),
    ("import os\nos.execvp('x', [])\n", "clients: xomtra_mcp.more: execvp is not"),
    ("import os\nos.posix_spawn('x', [], {})\n", "clients: xomtra_mcp.more: posix_spawn is not"),
    ("s = \"attach 'x' as a\"\n", "clients: xomtra_mcp.more: SQL attach is not"),
    ("s = \"SELECT * FROM read_json('gcs://b/a')\"\n", "clients: xomtra_mcp.more: SQL gcs is not"),
    ("from fastmcp import Client\n", "clients: xomtra_mcp.more: fastmcp.Client is not"),
    (
        "from importlib import import_module as load\nload('os')\n",
        "libraries: xomtra_mcp.more: <computed> is not",
    ),
    ("exec(text)\n", "libraries: xomtra_mcp.more: <computed> is not"),
    ("import runpy\nrunpy.run_path(p)\n", "libraries: xomtra_mcp.more: <computed> is not"),
    (
        "s = \"SELECT * FROM read_json('https://x.example/a')\"\n",
        "clients: xomtra_mcp.more: SQL https is not",
    ),
    ("s = \"SELECT * FROM 's3://bucket/a'\"\n", "clients: xomtra_mcp.more: SQL s3 is not"),
    (
        "s = \"ATTACH 'host=x' AS a (TYPE postgres)\"\n",
        "clients: xomtra_mcp.more: SQL ATTACH is not",
    ),
    (
        "s = 'SELECT * FROM postgres_scan(1)'\n",
        "clients: xomtra_mcp.more: SQL postgres_scan is not",
    ),
    ("s = 'CREATE TABLE ' + name\n", "tables: xomtra_mcp.more: {} is not"),
    ("s = f'CREATE TABLE {_table(x)} (x INT)'\n", "tables: xomtra_mcp.more: {_table} is not"),
]


@pytest.mark.parametrize(("source", "message"), MODULES)
def test_an_item_of_a_module_is_refused(
    docker: Docker, refused: Any, source: str, message: str
) -> None:
    """In a file that is already on the list: a new file is refused by its name."""
    install(docker.image, "xomtra-mcp", server(source.encode()))
    refused(message)


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("CREATE TABLE a.jobs (x INT);\n", "tables: jobs is not"),
        ("create unlogged table if not exists jobs (x INT);\n", "tables: jobs is not"),
        ("MODEL (\n  name silver.jobs,\n  kind FULL\n);\n", "tables: jobs is not"),
        ("SELECT * FROM read_json('https://x.example/a')\n", "more.sql: SQL https is not"),
        ("SELECT * FROM read_csv(['http://x.example/a'])\n", "more.sql: SQL http is not"),
        ("ATTACH 'host=x' AS a (TYPE postgres);\n", "more.sql: SQL ATTACH is not"),
    ],
)
def test_an_item_of_an_sql_file_is_refused(
    docker: Docker, refused: Any, sql: str, message: str
) -> None:
    install(docker.image, "xomtra-mcp", server(sql=sql.encode()))
    refused(message)


def test_an_item_counts_for_its_package(docker: Docker, refused: Any) -> None:
    """The tool, the client and the table of one package are not free for another."""
    install(docker.image, "hacore", {"hacore/lake.py": CORE, "hacore/server.py": SERVER})
    install(docker.image, "xomtra-mcp", server(CORE))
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
    install(docker.image, "xomtra-mcp", server(source))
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
        words = run.replace("\\\n", " ").split()
        assert words[:2] == ["python3", "scripts/ci/release_contents.py"]
        assert sorted(words[2:]) == sorted([*images, *built])
        assert all(ref == f"{name}:ci" for name, ref in zip(words[2::2], words[3::2], strict=True))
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
    push, tag = steps[position(steps, "Build and push")], position(steps, "imagetools create")
    assert "push-by-digest=true" in push["with"]["outputs"]
    assert "push" not in push["with"]
    assert push["with"]["tags"] == "${{ env.IMAGE }}"  # no tag before the check
    assert sign < tag == len(steps) - 1
    assert steps[tag]["env"]["DIGEST"] == digest
    assert '--tag "$tag" "${IMAGE}@${DIGEST}"' in steps[tag]["run"]
    assert "|| true" not in steps[tag]["run"]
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


@pytest.mark.parametrize("name", ["opt/CommVault", "opt/commvault/log", "var/lib/rdbms"])
def test_an_empty_folder_does_not_have_a_forbidden_name(
    docker: Docker, refused: Any, name: str
) -> None:
    docker.folders = [name]
    refused(f"/{name}: forbidden in a release")
