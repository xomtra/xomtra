"""consistency (ADR 124, MOST 4.6): the rules on a synthetic project folder.

The project's real files are not public; every test builds its own small folder. The
synthetic files use the en dash of the MOST templates.
"""

# ruff: noqa: RUF001

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest


def load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


SCRIPT = Path(__file__).resolve().parent.parent / "consistency.py"
c = load("consistency_under_test", SCRIPT)

ROADMAP = """# Roadmapa test
Stav k 2026-01-10 10:00 · poslední ADR 002 · poslední změna RM-005
Nadřazené: přijaté ADR, HLD, Plán.

## Do Gate β (kritéria: Plán kap. 3)
| ID | Výsledek | Zdroj | Vazba | Štítek | Náklad | Horizont | Stav | Závisí na | Odkazy |
|---|---|---|---|---|---|---|---|---|---|
| RM-001 | instalace | bod β1; ADR 001 | Plán 3 | gate-beta | M | Teď | Hotovo | – | #10 |
| RM-002 | návod je úplný | pokyn vlastníka 2026-01-05 | – | docs | S | Další | Plán | RM-001 | – |
| RM-003 | jedna cesta | N-001 | – | infra | S | Další | Běží | – | #11 |

## Do Gate 1.0 (kritéria: Plán kap. 4)
| ID | Výsledek | Zdroj | Vazba | Štítek | Náklad | Stav | Závisí na | Odkazy |
|---|---|---|---|---|---|---|---|---|
| RM-004 | zálohy s testem obnovy | bod 1.0/1 | Plán 4 | infra | M | Plán | – | – |

## Podmíněně (jen zdroj ADR se spouštěčem)
| ID | Výsledek | Zdroj | Vazba | Spouštěč | Stav |
|---|---|---|---|---|---|
| RM-005 | škálování | ADR 002 | Plán 4 | benchmark | Plán |

## Čeká na vlastníka
- nic
"""
JOURNAL = """# Žurnál roadmapy
Změn rozsahu a milníku od poslední velké revize: 0 z 5

2026-01-01 · RM-001–RM-005 · zařazení · ADR 001, ADR 002, bod β1 · koordinátor
2026-01-05 · RM-002 · zařazení · pokyn vlastníka „doplň návod“; nemění HLD, Plán ani výchozí \
chování · koordinátor
2026-01-09 · RM-001 · uzavření · merge #10 · vlákno
"""
REGISTER = """# Rejstřík ADR test (stav k 2026-01-10)

Další volné číslo: **004**

| ADR | Název | Stav | Datum stavu | Soubor | Mění | Roadmapa |
|---|---|---|---|---|---|---|
| 001 | Instalace | PŘIJATO, implementace RM-001 | 2026-01-01 | `t/ADR-001.md` | Plán 3 | RM-001 |
| 002 | Škálování | PŘIJATO, implementace RM-005 | 2026-01-01 | `t/ADR-002.md` | – | RM-005 |
| 003 | Rezerva | REZERVOVÁNO | 2026-01-02 | – | – | – |
"""
IDEAS = """# Registr námětů
**Aktivních:** 1 (z toho 0 dluhů).

| ID | Název | Typ | Stav | Hodnota / náklad | Nejdřív | Revidovat do |
|---|---|---|---|---|---|---|
| N-001 | Jedna cesta | dluh | Vybráno → RM-003 | – / – | – | 2026-02-01 |
| N-002 | Nápad | produkt | Nový | – / – | – | 2026-02-01 |
"""
PLAN = """# Plán
## 3. Cesta k Gate β
### Gate β (veřejná beta)
1. instalace;
2. analýzy.
## 4. Beta
### Gate 1.0 (vydání)
1. zálohy.
"""
FILES = {
    "pamet/roadmapa.md": ROADMAP,
    "pamet/roadmapa-zurnal.md": JOURNAL,
    "pamet/xomtra/rozhodnuti.md": REGISTER,
    "pamet/namety.md": IDEAS,
    "hld/plan.md": PLAN,
    "hld/HLD.md": "# HLD\n## 1. Účel\n",
    "t/ADR-001.md": "# ADR 001 – Instalace\n**Zapracováno:** Plán – kap. 3 · 2026-01-01\n",
    "t/ADR-002.md": "# ADR 002 – Škálování\n",
}


def project(tmp_path: Path, **changes: tuple[str, str]) -> Path:
    """The synthetic folder; each change replaces text in one file (key = path, / as __)."""
    for rel, original in FILES.items():
        key = rel.replace("/", "__").replace("-", "_").replace(".", "_")
        old, new = changes.get(key, ("", ""))
        assert old in original, old
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(original.replace(old, new) if old else original, encoding="utf-8")
    return tmp_path


def run(root: Path, **kw: object) -> list[tuple[str, str, str, str]]:
    found = c.run(c.Project(root, **kw))
    return [(f.rule, f.severity, f.ids, f.text) for f in found]


def rules(root: Path) -> set[tuple[str, str, str]]:
    return {(r, s, i) for r, s, i, _ in run(root)}


ROAD = "pamet__roadmapa_md"
JOUR = "pamet__roadmapa_zurnal_md"
REG = "pamet__xomtra__rozhodnuti_md"
IDEA = "pamet__namety_md"


def test_consistent_project_has_no_finding(tmp_path: Path) -> None:
    assert run(project(tmp_path)) == []


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        # K1: the ADR is not in the register.
        ({ROAD: ("| bod β1; ADR 001 |", "| bod β1; ADR 009 |")}, ("K1", "chyba", "RM-001")),
        # K1: a closed item with a source in state NÁVRH (K2 is only for open items).
        ({REG: ("| PŘIJATO, implementace RM-001 |", "| NÁVRH |")}, ("K1", "chyba", "RM-001")),
        # K2: an open item with a source in state ODLOŽENO.
        ({REG: ("| PŘIJATO, implementace RM-005 |", "| ODLOŽENO |")}, ("K2", "chyba", "RM-005")),
        # K2: an idea source that was rejected.
        ({IDEA: ("| Vybráno → RM-003 |", "| Zamítnuto |")}, ("K2", "chyba", "RM-003")),
        # K1: an idea source not selected yet, or selected into an ADR.
        ({IDEA: ("| Vybráno → RM-003 |", "| Posouzeno |")}, ("K1", "chyba", "RM-003")),
        ({IDEA: ("| Vybráno → RM-003 |", "| Vybráno → ADR 001 |")}, ("K1", "chyba", "RM-003")),
        # K1: a gate criterion that the plan does not have.
        ({ROAD: ("| bod 1.0/1 |", "| bod 1.0/7 |")}, ("K1", "chyba", "RM-004")),
        # K1: no source at all.
        ({ROAD: ("| bod 1.0/1 |", "| nápad vlákna |")}, ("K1", "chyba", "RM-004")),
        # K1: an owner's order without the journal entry, or for a label that needs an ADR.
        ({JOUR: ("nemění HLD", "mění HLD")}, ("K1", "chyba", "RM-002")),
        ({JOUR: ("„doplň návod“", "doplň návod")}, ("K1", "chyba", "RM-002")),
        ({ROAD: ("| – | docs | S |", "| – | analyzy | S |")}, ("K1", "chyba", "RM-002")),
        # ... without a date, whose entry has another date, or only a range of IDs.
        ({ROAD: ("pokyn vlastníka 2026-01-05", "pokyn vlastníka")}, ("K1", "chyba", "RM-002")),
        (
            {ROAD: ("pokyn vlastníka 2026-01-05", "pokyn vlastníka 2026-01-04")},
            ("K1", "chyba", "RM-002"),
        ),
        (
            {JOUR: ("2026-01-05 · RM-002 · zařazení", "2026-01-05 · RM-001–RM-002 · zařazení")},
            ("K1", "chyba", "RM-002"),
        ),
        # K1: an item of Podmíněně needs an ADR as its source.
        ({ROAD: ("| ADR 002 | Plán 4 |", "| bod 1.0/1 | Plán 4 |")}, ("K1", "chyba", "RM-005")),
    ],
)
def test_source_rules(
    tmp_path: Path, change: dict[str, tuple[str, str]], expected: tuple[str, str, str]
) -> None:
    assert expected in rules(project(tmp_path, **change))


def test_k11_implementation_without_valid_source_blocks(tmp_path: Path) -> None:
    root = project(tmp_path, **{REG: ("| PŘIJATO, implementace RM-001 |", "| ZAMÍTNUTO |")})
    found = rules(root)
    assert ("K11", "chyba", "RM-001") in found
    assert c.main(["--root", str(root)]) == 2


def test_running_item_without_pr_is_not_k11(tmp_path: Path) -> None:
    root = project(tmp_path, **{IDEA: ("| Vybráno → RM-003 |", "| Nový |")})
    assert ("K11", "chyba", "RM-003") in rules(root)
    root = project(
        tmp_path,
        **{
            IDEA: ("| Vybráno → RM-003 |", "| Nový |"),
            ROAD: ("| Běží | – | #11 |", "| Běží | – | – |"),
        },
    )
    found = rules(root)
    assert ("K1", "chyba", "RM-003") in found
    assert not [f for f in found if f[0] == "K11"]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({ROAD: ("Stav k 2026-01-10 10:00", "Stav 2026-01-10")}, ("K8", "chyba", "-")),
        ({ROAD: ("| Horizont | Stav |", "| Stav | Horizont |")}, ("K8", "chyba", "-")),
        ({ROAD: ("| RM-004 |", "| RM-003 |")}, ("K8", "chyba", "RM-003")),
        (
            {ROAD: ("| Další | Plán | RM-001 |", "| Další | Hotovo | RM-001 |")},
            ("K8", "chyba", "RM-002"),
        ),
        (
            {ROAD: ("| Další | Plán | RM-001 |", "| Další | Rozpracováno | RM-001 |")},
            ("K8", "chyba", "RM-002"),
        ),
        (
            {ROAD: ("| Další | Plán | RM-001 |", "| Další | Plán (od pondělí) | RM-001 |")},
            ("K8", "varování", "RM-002"),
        ),
        (
            {ROAD: ("| Další | Plán | RM-001 |", "| Později | Plán | RM-001 |")},
            ("K8", "chyba", "RM-002"),
        ),
        # Done without a closing entry in the journal.
        ({JOUR: ("· RM-001 · uzavření ·", "· RM-001 · poznámka ·")}, ("K8", "chyba", "RM-001")),
        # Done with a remark still needs a closing entry.
        (
            {
                ROAD: ("| Teď | Hotovo | – | #10 |", "| Teď | Hotovo (ověřeno) | – | #10 |"),
                JOUR: ("· RM-001 · uzavření ·", "· RM-001 · poznámka ·"),
            },
            ("K8", "chyba", "RM-001"),
        ),
        # A row gone without vyřazení or komprese.
        ({ROAD: ("| RM-004 | zálohy", "| RM-006 | zálohy")}, ("K8", "chyba", "RM-004")),
        # A journal entry with four fields.
        ({JOUR: ("· merge #10 · vlákno", "· merge #10")}, ("K8", "chyba", "-")),
        # Register: state outside 4.2, missing file, duplicate number.
        (
            {REG: ("| PŘIJATO, implementace RM-005 |", "| PŘIJATO, rozpracováno |")},
            ("K8", "chyba", "ADR 002"),
        ),
        ({REG: ("`t/ADR-002.md`", "`t/ADR-chybi.md`")}, ("K8", "chyba", "ADR 002")),
        ({REG: ("| 003 | Rezerva |", "| 002 | Rezerva |")}, ("K8", "chyba", "ADR 002")),
        # K12: next free number and idea IDs.
        ({REG: ("**004**", "**005**")}, ("K12", "chyba", "-")),
        ({IDEA: ("| N-002 |", "| N-001 |")}, ("K12", "chyba", "N-001")),
        ({IDEA: ("| Nový |", "| Rozpracováno |")}, ("K12", "varování", "N-002")),
    ],
)
def test_shape_rules(
    tmp_path: Path, change: dict[str, tuple[str, str]], expected: tuple[str, str, str]
) -> None:
    assert expected in rules(project(tmp_path, **change))


def test_closed_row_removed_by_compression_is_fine(tmp_path: Path) -> None:
    road = ROADMAP.splitlines(keepends=True)
    row = next(ln for ln in road if ln.startswith("| RM-001 "))
    entry = "2026-01-10 · RM-001 · komprese: hotové řádky do historie · ADR 001 · vlákno\n"
    root = project(
        tmp_path,
        **{ROAD: (row, ""), JOUR: ("· merge #10 · vlákno\n", "· merge #10 · vlákno\n" + entry)},
    )
    assert not [f for f in run(root) if "zmizela" in f[3]]


def test_compression_of_another_row_does_not_cover_a_vanished_row(tmp_path: Path) -> None:
    road = ROADMAP.splitlines(keepends=True)
    row = next(ln for ln in road if ln.startswith("| RM-001 "))
    entry = "2026-01-10 · RM-004 · komprese: hotové řádky do historie · ADR 001 · vlákno\n"
    root = project(
        tmp_path,
        **{ROAD: (row, ""), JOUR: ("· merge #10 · vlákno\n", "· merge #10 · vlákno\n" + entry)},
    )
    assert ("K8", "chyba", "RM-001") in rules(root)


@pytest.mark.parametrize(
    "change",
    [
        {ROAD: ("| RM-004 | zálohy", "| vnitřní-údaj-43 | zálohy")},
        {REG: ("| 003 | Rezerva |", "| vnitřní-údaj-43 | Rezerva |")},
    ],
)
def test_invalid_id_cell_is_not_printed(
    tmp_path: Path, change: dict[str, tuple[str, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert c.main(["--root", str(project(tmp_path, **change))]) == 1
    out = capsys.readouterr().out
    assert "neodpovídá gramatice 17.13" in out or "číslo není NNN" in out
    assert "vnitřní-údaj-43" not in out


def test_now_cap(tmp_path: Path) -> None:
    root = project(tmp_path, **{ROAD: ("| Další | Plán | RM-001 |", "| Teď | Plán | RM-001 |")})
    assert run(root) == []
    assert ("K8", "chyba", "-") in {(r, s, i) for r, s, i, _ in run(root, now_cap=0)}


def test_size_warning(tmp_path: Path) -> None:
    root = project(tmp_path, **{ROAD: ("- nic\n", "- nic\n" + "x" * 9000 + "\n")})
    assert ("K8", "varování", "-") in rules(root)


def test_missing_file_is_reported(tmp_path: Path) -> None:
    root = project(tmp_path)
    (root / "pamet/namety.md").unlink()
    assert ("K8", "chyba", "-") in rules(root)


def test_idea_prefix_of_most(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        **{ROAD: ("| N-001 |", "| NM-001 |"), IDEA: ("| N-001 |", "| NM-001 |")},
    )
    assert run(root, idea_prefix="NM") == []


def test_output_has_ids_and_lines_but_no_quotes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "vnitřní-údaj-42"
    root = project(tmp_path, **{ROAD: ("| bod 1.0/1 |", f"| {secret} |")})
    assert c.main(["--root", str(root)]) == 1
    out = capsys.readouterr().out
    assert "pamet/roadmapa.md:15 RM-004" in out
    assert secret not in out
    assert c.main(["--root", str(project(tmp_path))]) == 0


ALLOWED = {"__future__", "argparse", "re", "sys", "dataclasses", "datetime", "pathlib"}
SAFE_CALLS = {
    # builtins without side effects, print and sys.exit
    *("all", "any", "bool", "chr", "dict", "enumerate", "int", "len", "max", "min", "next"),
    *("print", "range", "set", "sorted", "str", "sum", "zip", "exit"),
    # argparse, dataclasses, datetime, re
    *("ArgumentParser", "add_argument", "parse_args", "field", "timedelta", "fromisoformat"),
    *("today", "compile", "escape", "findall", "fullmatch", "match", "search", "group"),
    # reading paths and str, list, dict and set methods
    *("glob", "is_file", "read_text", "relative_to", "encode", "isdigit", "join", "lstrip"),
    *("rpartition", "split", "splitlines", "startswith", "strip", "append", "get", "items"),
    *("setdefault", "values"),
}


def test_no_network_no_processes_no_writes() -> None:
    """ADR 124 point 4: no network module, no process, nothing written."""
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imported |= {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    assert imported <= ALLOWED
    own = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.ClassDef)}
    calls = {
        node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
    }
    # An allowlist, not a denylist: any other call (Path.touch, symlink_to, open, …) fails.
    assert calls - own <= SAFE_CALLS
    # The script's own names may not hide a writing or process call behind that exemption.
    assert not own & {"open", "touch", "unlink", "write_text", "write_bytes", "mkdir", "rmdir"}
    assert not own & {"rename", "replace", "symlink_to", "chmod", "system", "popen", "exec"}


@pytest.mark.parametrize(
    ("source", "valid"),
    [
        # MOST 4.6 K1: a blocking bug with an issue and a small debt in the budget of a
        # review are sources; offline (ADR 124 point 4) their reference is not looked up.
        ("issue #12", True),
        ("chyba #12", True),
        ("dluh S, rozpočet malého dluhu z revize 2026-01-31", True),
        # Anything else without ADR, idea, gate or owner's order is no source.
        ("issue 12", False),
        ("rozpočet bez revize", False),
        ("výběr vlastníka", False),
    ],
)
def test_accepted_free_text_sources(tmp_path: Path, source: str, valid: bool) -> None:
    root = project(tmp_path, **{ROAD: ("| bod 1.0/1 |", f"| {source} |")})
    assert (("K1", "chyba", "RM-004") in rules(root)) is not valid
