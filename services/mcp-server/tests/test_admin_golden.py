"""What an administrator uses: the pages, the saved settings, the commands, the variables.

For the pages the recorded result (:mod:`xomtra_testing.golden`) holds the headings, links
and forms, not the whole text, so that a corrected sentence needs no new record. The
commands and ``XOMTRA_*`` variables are what compose, the add-on and scripts of users
name, so they have to work wherever the code moves.
"""

import importlib.metadata
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr
from pydantic_settings import BaseSettings

from hacore.lake import install_extensions
from xomtra_ingest.settings import IngestSettings
from xomtra_mcp import __version__
from xomtra_mcp.access import MemoryAccessStore
from xomtra_mcp.admin.analysis import MemorySettingsStore
from xomtra_mcp.admin.app import ALL_VIEWS, AdminApp
from xomtra_mcp.admin.config import AdminSettings
from xomtra_mcp.admin.instance import MemoryAdminInstanceStore
from xomtra_mcp.answer_sets import MemoryAnswerSetStore
from xomtra_mcp.audit import MemoryAuditSink
from xomtra_mcp.config import Settings
from xomtra_mcp.data import DataAccess
from xomtra_mcp.freshness import Freshness
from xomtra_mcp.reader_filter import MemoryReaderFilterStore
from xomtra_mcp.tokens import MemoryTokenStore
from xomtra_testing import golden

from . import conftest

GOLDEN = Path(__file__).parent / "golden"
ROOT = Path(__file__).resolve().parents[3]
SOURCES = ("packages", "services")
BASE = "https://xomtra.lan"
FIXED = datetime(2025, 3, 12, 10, 20, tzinfo=UTC)

# ---- pages -----------------------------------------------------------------------


@pytest.fixture(scope="module")
def data(tmp_path_factory: pytest.TempPathFactory) -> Iterator[DataAccess]:
    install_extensions(conftest.EXT)
    base = tmp_path_factory.mktemp("admin")
    paths = str(base / "c.ducklake"), str(base / "data") + "/"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(conftest, "NOW", FIXED)
        conftest._seed(*paths)
    access = DataAccess.local(*paths, extension_dir=conftest.EXT, timezone=conftest.TZ)
    yield access
    access.close()


class Installation:
    """The admin with stores in memory; without a sign-in everybody is an administrator."""

    def __init__(self, data: DataAccess | None) -> None:
        self.settings, self.audit = MemorySettingsStore(), MemoryAuditSink()
        self.access = MemoryAccessStore()
        self.reader, self.answers = MemoryReaderFilterStore(), MemoryAnswerSetStore()
        self.answers.seed("profile:default", "Default", "## Basic rules\n- One.", origin="default")
        self.answers.activate("profile:default", "xomtra:install")
        self.admin = AdminApp(
            AdminSettings(auth_mode="none", base_url=BASE, timezone=conftest.TZ),  # type: ignore[arg-type]
            data=data,
            audit=self.audit,
            analysis=self.settings,
            access=self.access,
            tokens=MemoryTokenStore(),
            reader_filter=self.reader,
            answer_sets=self.answers,
            instances=MemoryAdminInstanceStore(),
        )
        if data is not None:
            # A page shows the banner of stale data only once a read in the background has
            # finished: wait for it here, so that every page has it, on a slow machine too.
            self.admin.freshness = fresh = Freshness(data, ttl=3600, timeout=60)
            assert fresh.parts(ALL_VIEWS)["states"].status == "stale"
        self.app: Any = self.admin.build()

    def client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app),
            base_url=BASE,
            headers={"origin": BASE},
        )

    def routes(self) -> list[tuple[str, tuple[str, ...]]]:
        app = self.app
        while not hasattr(app, "routes"):
            app = app.app
        return [(r.path, tuple(sorted(r.methods - {"HEAD"}))) for r in app.routes]


class Shape(HTMLParser):
    def __init__(self, text: str) -> None:
        super().__init__()
        self.headings: list[str] = []
        self.links: set[str] = set()
        self.forms: list[dict[str, Any]] = []
        self._in: str | None = None
        self.feed(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag in {"title", "h1", "h2", "h3"}:
            self._in = tag
            self.headings.append(f"{tag}: ")
        elif tag == "a" and a.get("href"):
            self.links.add(str(a["href"]))
        elif tag == "form":
            self.forms.append(
                {"to": f"{a.get('method', 'get')} {a.get('action', '')}", "fields": []}
            )
        elif tag in {"input", "select", "textarea", "button"} and a.get("name") and self.forms:
            kept = {k: a[k] for k in ("name", "type", "value", "min", "max", "step") if k in a}
            if "checked" in a:
                kept["checked"] = "yes"
            self.forms[-1]["fields"].append({"tag": tag, **kept})
        elif tag == "option" and self.forms:
            options = self.forms[-1]["fields"][-1].setdefault("options", [])
            options.append(a.get("value"))
            if a.get("value") is None:  # its text is the value
                self._in = "option"

    def handle_endtag(self, tag: str) -> None:
        if tag == self._in:
            self._in = None

    def handle_data(self, data: str) -> None:
        if self._in == "option":
            self.forms[-1]["fields"][-1]["options"][-1] = data.strip()
            self._in = None
        elif self._in:
            self.headings[-1] += data


async def test_the_pages_are_the_recorded_ones(data: DataAccess) -> None:
    home = Installation(data)
    pages: dict[str, Any] = {}
    async with home.client() as client:
        paths = [path for path, methods in home.routes() if "GET" in methods]
        for path in [*paths, "/admin/roles/xomtra.Reader", "/admin/catalog?q=teplota"]:
            if "{" in path:
                continue
            r = await client.get(path)
            kind = r.headers.get("content-type", "").split(";")[0]
            page: dict[str, Any] = {"status": r.status_code, "type": kind}
            if "location" in r.headers:
                page["location"] = r.headers["location"]
            if kind == "text/html":
                shape = Shape(r.text.replace(__version__, "<version>"))
                page |= {"headings": shape.headings, "links": sorted(shape.links)}
                page["forms"] = shape.forms
            elif kind == "application/json" and isinstance(r.json(), dict):
                page["keys"] = sorted(r.json())
            pages[path] = page
    assert sum(p["status"] == 200 for p in pages.values()) >= 20
    routes = [f"{path} {' '.join(methods)}" for path, methods in home.routes()]
    golden.check(GOLDEN / "admin_pages.json", {"routes": routes, "pages": pages})


# ---- settings ----------------------------------------------------------------------


def _values(field: dict[str, Any]) -> list[str]:
    """A value to save that is not the shown one, and one to refuse."""
    if field["tag"] == "select":
        return [str(field["options"][-1]), "no such option"]
    return [str(field.get("max") or field.get("min") or "1"), "x"]


async def test_saved_settings_are_the_recorded_ones(data: DataAccess) -> None:
    """Every setting of the pages with a form for each: the answer, what is stored under
    which key, and what the audit records."""
    home = Installation(data)
    saved: dict[str, Any] = {}
    out: dict[str, Any] = {"saved": saved}
    async with home.client() as client:
        for path in ("/admin/retention", "/admin/analysis"):
            for form in Shape((await client.get(path)).text).forms:
                fields = {f["name"]: f for f in form["fields"]}
                if "key" not in fields or "value" not in fields:
                    continue
                key = fields["key"]["value"]
                for value in _values(fields["value"]):
                    before = len(home.settings.changes)
                    sent = {"key": key, "value": value, "confirm": "1", "reason": "test"}
                    r = await client.post(path, data=sent)
                    stored = [(c.key, c.value) for c in home.settings.changes[before:]]
                    saved[f"{path} {key}={value}"] = {"status": r.status_code, "stored": stored}
        role = "/admin/roles/xomtra.Reader"
        (save,) = [
            {
                f["name"]: f.get("value", "")
                for f in form["fields"]
                if f.get("type") != "checkbox" or "checked" in f
            }
            for form in Shape((await client.get(role)).text).forms
            if "max_rows" in {f["name"] for f in form["fields"]}
        ]
        other = (
            ("/admin/platforms", {"action": "on", "host": "assistant.example.org"}),
            ("/admin/platforms", {"action": "off", "host": "claude.ai"}),
            ("/admin/platforms", {"action": "remove", "host": "grok.com"}),
            ("/admin/answers", {"action": "create", "name": "Short"}),
            ("/admin/reader", {**save, "action": "save", "max_rows": "500"}),
            ("/admin/reader", {"action": "hide", "entity": "sensor.temp", "reason": "test"}),
            ("/admin/reader", {"action": "show", "entity": "person.jana"}),
        )
        for path, sent in other:
            r = await client.post(path, data=sent)
            assert r.status_code == 303, (path, sent)
    out["platforms"] = {p.host: p.enabled for p in home.access.platforms()}
    reader = home.reader.current()
    assert reader is not None
    out["reader"] = json.loads(json.dumps(reader.to_json()))
    out["profiles"] = sorted(p.set.name for p in home.answers.profiles())
    assert sum(bool(o.get("stored")) for o in saved.values()) == 8
    assert all(o["status"] == 400 for name, o in saved.items() if name.endswith(("=x", "option")))
    records = [f"{r.tool} {r.decision}" for r in home.audit.records if r.tool.startswith("admin:")]
    golden.check(GOLDEN / "admin_settings.json", {**out, "audit": records})


# ---- commands ----------------------------------------------------------------------

# Written out, not searched for: these names have to stay when the files move.
COMMANDS = (
    "hacore.lake",
    "hacore.migrations",
    "hacore.public.change_null",
    "hacore.public.correlation_null",
    "hacore.public.crosshouse",
    "hacore.public.fetch",
    "hacore.public.rating_kit",
    "hacore.public.usefulness_gate",
    "hacore.public.usefulness_sample",
    "hacore.synthetic.anomaly_eval",
    "hacore.synthetic.benchmark",
    "hacore.synthetic.evaluate",
    "hacore.synthetic.memory",
    "xomtra_ingest",
    "xomtra_mcp.admin",
    "xomtra_mcp.desktop",
)
# They have no --help and start at once.
WITHOUT_HELP = ("hacore.migrations.lake", "hacore.secrets_init", "xomtra_mcp")


def _usage(module: str) -> dict[str, Any]:
    done = subprocess.run(  # noqa: S603 - the interpreter that runs the test
        [sys.executable, "-m", module, "--help"],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env={k: v for k, v in os.environ.items() if not k.startswith("XOMTRA_")},
    )
    text = done.stdout + done.stderr
    words = set(re.findall(r"(?<![\w-])--?[a-z][\w-]*|\{[^}]+\}", text))
    return {"exit": done.returncode, "options": sorted("".join(w.split()) for w in words)}


def test_the_commands_are_the_recorded_ones() -> None:
    with ThreadPoolExecutor(max_workers=4) as pool:
        used = dict(zip(COMMANDS, pool.map(_usage, COMMANDS), strict=True))
    for module in WITHOUT_HELP:
        found = importlib.util.find_spec(module)
        assert found is not None, module
        if found.submodule_search_locations is not None:
            assert importlib.util.find_spec(f"{module}.__main__"), module
    scripts = {
        e.name
        for e in importlib.metadata.entry_points(group="console_scripts")
        if e.name.startswith("xomtra-")
    }
    golden.check(GOLDEN / "admin_commands.json", {"python -m": used, "scripts": sorted(scripts)})


def test_no_command_is_missing_in_the_list() -> None:
    found = set()
    for file in _sources():
        if file.name == "__main__.py" or 'if __name__ == "__main__"' in file.read_text("utf-8"):
            parts = file.with_suffix("").parts
            name = ".".join(parts[parts.index("src") + 1 :])
            found.add(name.removesuffix(".__main__"))
    assert found == {*COMMANDS, *WITHOUT_HELP}


# ---- variables ---------------------------------------------------------------------


def _sources() -> list[Path]:
    return [f for top in SOURCES for f in (ROOT / top).glob("*/src/**/*.py")]


def _default(value: Any) -> Any:
    if isinstance(value, SecretStr):
        return "<secret>" if value.get_secret_value() else ""
    if isinstance(value, dict | list | str | int | float | bool | None):
        return value
    return str(value)


def test_the_variables_are_the_recorded_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [n for n in os.environ if n.startswith("XOMTRA_") and n != golden.WRITE]:
        monkeypatch.delenv(name)
    fields: dict[str, Any] = {}
    kinds: tuple[type[BaseSettings], ...] = (Settings, AdminSettings, IngestSettings)
    for kind in kinds:
        fields[kind.__name__] = {
            f"XOMTRA_{name.upper()}": _default(field.get_default(call_default_factory=True))
            for name, field in kind.model_fields.items()
        }
    named = {
        m
        for f in _sources()
        for m in re.findall(r"\bXOMTRA_[A-Z0-9_]*[A-Z0-9]\b", f.read_text("utf-8"))
    }
    golden.check(
        GOLDEN / "admin_variables.json", {"settings": fields, "named in the code": sorted(named)}
    )
