"""consistency (ADR 124, MOST 4.6): the rules on a synthetic project folder.

The project's real files are not public; every test builds its own small folder. The
synthetic files use the en dash of the MOST templates.
"""

# ruff: noqa: RUF001

from __future__ import annotations

import ast
import importlib.util
import sys
from datetime import date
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
RESERVATIONS = """# Registr rezervací
## Migrace
| Komponenta | Číslo | Vlákno / PR | Stav | Pozn. |
|---|---|---|---|---|
| audit | 0001 | #10 | použito | – |
| audit | 0002 | – | rezervováno 2026-01-09 | – |

## ADR
| Číslo | Téma | Stav |
|---|---|---|
| 002 | škálování | použito |
| 003 | rezerva | rezervováno |
| 004 | – | další volné |
"""
NOTE = """# Předávací poznámka
Hotovo: RM-001 (ADR 001), další volné ADR 004; navazuje N-002.
"""
FILES = {
    "pamet/roadmapa.md": ROADMAP,
    "pamet/roadmapa-zurnal.md": JOURNAL,
    "pamet/xomtra/rozhodnuti.md": REGISTER,
    "pamet/namety.md": IDEAS,
    "hld/plan.md": PLAN,
    "pamet/xomtra/rezervace.md": RESERVATIONS,
    "hld/HLD.md": "# HLD\n## 1. Účel\n",
    "t/predavaci-poznamka-2026-01-09.md": NOTE,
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
    kw.setdefault("today", date(2026, 1, 10))
    found = c.run(c.Project(root, **kw))
    return [(f.rule, f.severity, f.ids, f.text) for f in found]


def rules(root: Path) -> set[tuple[str, str, str]]:
    return {(r, s, i) for r, s, i, _ in run(root)}


ROAD = "pamet__roadmapa_md"
JOUR = "pamet__roadmapa_zurnal_md"
REG = "pamet__xomtra__rozhodnuti_md"
IDEA = "pamet__namety_md"
RES = "pamet__xomtra__rezervace_md"
NOTE_KEY = "t__predavaci_poznamka_2026_01_09_md"
HLD = "hld__HLD_md"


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
    # RM-002 (docs) in Teď is the only finding: K10, no item that verifies value.
    assert run(root) == [("K10", "varování", "-", "v Teď málo položek ověření hodnoty")]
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
        **{
            ROAD: ("| N-001 |", "| NM-001 |"),
            IDEA: (
                "| N-001 | Jedna cesta | dluh | Vybráno → RM-003 | – / – | – | 2026-02-01 |\n"
                "| N-002 |",
                "| NM-001 | Jedna cesta | dluh | Vybráno → RM-003 | – / – | – "
                "| 2026-02-01 |\n| NM-002 |",
            ),
            NOTE_KEY: ("N-002", "NM-002"),
        },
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
    *("today", "compile", "escape", "sub", "findall", "fullmatch", "match", "search", "group"),
    # reading paths and str, list, dict and set methods
    *(
        "glob",
        "rglob",
        "is_file",
        "read_text",
        "relative_to",
        "encode",
        "isdigit",
        "join",
        "lstrip",
    ),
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


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        # K3: a selected idea without a link, or with a link that does not exist.
        ({IDEA: ("| Vybráno → RM-003 |", "| Vybráno |")}, ("K3", "chyba", "N-001")),
        ({IDEA: ("| Vybráno → RM-003 |", "| Vybráno → RM-009 |")}, ("K3", "chyba", "N-001")),
        ({IDEA: ("| Vybráno → RM-003 |", "| Vybráno → ADR 009 |")}, ("K3", "chyba", "N-001")),
        # K3: an item from an idea removed without the idea returning to the register.
        (
            {ROAD: ("| Další | Běží | – | #11 |", "| Další | Vyřazeno | – | #11 |")},
            ("K3", "chyba", "RM-003 N-001"),
        ),
        # K4: an accepted ADR without an item, old (error) and young (warning).
        (
            {
                ROAD: ("| ADR 002 | Plán 4 |", "| ADR 001 | Plán 4 |"),
                REG: ("RM-005 | 2026-01-01 |", "RM-005 | 2025-12-01 |"),
            },
            ("K4", "chyba", "ADR 002"),
        ),
        ({ROAD: ("| ADR 002 | Plán 4 |", "| ADR 001 | Plán 4 |")}, ("K4", "varování", "ADR 002")),
        # K4: an implemented ADR with an open item.
        (
            {
                REG: (
                    "| PŘIJATO, implementace RM-005 | 2026-01-01 |",
                    "| IMPLEMENTOVÁNO | 2025-12-01 |",
                )
            },
            ("K4", "chyba", "ADR 002"),
        ),
        # K5: an accepted ADR that changes the plan without the line Zapracováno.
        ({REG: ("`t/ADR-002.md` | – |", "`t/ADR-002.md` | Plán 4 |")}, ("K5", "chyba", "ADR 002")),
        # K5: the link of an item, or the chapter of its milestone, does not exist.
        (
            {ROAD: ("| bod β1; ADR 001 | Plán 3 |", "| bod β1; ADR 001 | HLD 7 |")},
            ("K5", "chyba", "RM-001"),
        ),
        ({ROAD: ("(kritéria: Plán kap. 4)", "(kritéria: Plán kap. 8)")}, ("K5", "chyba", "RM-004")),
        # K7: a dependency, a register link or a reference in a note that does not exist.
        ({ROAD: ("| Plán | RM-001 |", "| Plán | RM-009 |")}, ("K7", "chyba", "RM-002")),
        (
            {
                REG: (
                    "| 2026-01-01 | `t/ADR-002.md` | – | RM-005 |",
                    "| 2026-01-01 | `t/ADR-002.md` | – | RM-005, RM-008 |",
                )
            },
            ("K7", "chyba", "ADR 002"),
        ),
        ({NOTE_KEY: ("RM-001 (ADR 001)", "RM-009 (ADR 001)")}, ("K7", "chyba", "RM-009")),
        ({NOTE_KEY: ("RM-001 (ADR 001)", "RM-001 (ADR 007)")}, ("K7", "chyba", "ADR 007")),
        ({NOTE_KEY: ("navazuje N-002", "navazuje N-007")}, ("K7", "chyba", "N-007")),
        # K7 in HLD and the plan.
        ({HLD: ("## 1. Účel\n", "## 1. Účel\nViz RM-009.\n")}, ("K7", "chyba", "RM-009")),
        ({HLD: ("## 1. Účel\n", "## 1. Účel\nViz ADR 008.\n")}, ("K7", "chyba", "ADR 008")),
        ({"hld__plan_md": ("2. analýzy.", "2. analýzy (RM-009).")}, ("K7", "chyba", "RM-009")),
        ({"hld__plan_md": ("2. analýzy.", "2. analýzy (N-009).")}, ("K7", "chyba", "N-009")),
        ({NOTE_KEY: ("Hotovo:", "Hotovo bod 2 roadmapy:")}, ("K7", "varování", "-")),
        (
            {HLD: ("## 1. Účel\n", "## 1. Účel\n| Úkol | Stav |\n|---|---|\n| sklad | Běží |\n")},
            ("K9", "varování", "-"),
        ),
        # K10: a running item without a dated trace for 14 days.
        (
            {JOUR: ("2026-01-01 · RM-001–RM-005", "2025-12-01 · RM-001–RM-005")},
            ("K10", "varování", "RM-003"),
        ),
        # K10: Teď without items that verify value.
        (
            {ROAD: ("| Další | Plán | RM-001 |", "| Teď | Plán | RM-001 |")},
            ("K10", "varování", "-"),
        ),
        # K12: the reservation register against the ADR register.
        (
            {RES: ("| 004 | – | další volné |", "| 005 | – | další volné |")},
            ("K12", "chyba", "ADR 005"),
        ),
        (
            {RES: ("| 003 | rezerva | rezervováno |", "| 003 | rezerva | použito |")},
            ("K12", "varování", "ADR 003"),
        ),
        (
            {RES: ("| 002 | škálování | použito |", "| 002 | škálování | rezervováno |")},
            ("K12", "varování", "ADR 002"),
        ),
        (
            {
                RES: (
                    "| 004 | – | další volné |",
                    "| 004 | x | rezervováno |\n| 005 | – | další volné |",
                )
            },
            ("K12", "chyba", "ADR 004"),
        ),
        ({RES: ("| audit | 0002 |", "| audit | 0001 |")}, ("K12", "chyba", "0001")),
        # K12: the stated counts of the idea register.
        ({IDEA: ("**Aktivních:** 1", "**Aktivních:** 2")}, ("K12", "varování", "-")),
        ({IDEA: ("(z toho 0 dluhů)", "(z toho 1 dluhů)")}, ("K12", "varování", "-")),
    ],
)
def test_link_rules(
    tmp_path: Path, change: dict[str, tuple[str, str]], expected: tuple[str, str, str]
) -> None:
    assert expected in rules(project(tmp_path, **change))


@pytest.mark.parametrize(
    ("labels", "warns"),
    [
        # ADR 099: at least 3 of 5 open Teď items verify value, as a share.
        (["analyzy", "hodnota"], False),
        (["analyzy", "hodnota", "docs"], False),  # 2 of 3 is above 3 of 5
        (["analyzy", "hodnota", "analyzy", "docs", "infra"], False),
        (["analyzy", "hodnota", "docs", "docs", "infra"], True),
        (["docs"], True),
        ([], False),  # an empty Teď has no share
    ],
)
def test_value_share_of_now(tmp_path: Path, labels: list[str], warns: bool) -> None:
    rows = "".join(
        f"| RM-{n:03d} | x | ADR 001 | Plán 3 | {label} | S | Teď | Plán | – | – |\n"
        for n, label in enumerate(labels, 10)
    )
    entry = "".join(
        f"2026-01-09 · RM-{n:03d} · zařazení · ADR 001 · koordinátor\n"
        for n in range(10, 10 + len(labels))
    )
    root = project(
        tmp_path,
        **{
            ROAD: ("| #11 |\n", "| #11 |\n" + rows),
            JOUR: ("· merge #10 · vlákno\n", "· merge #10 · vlákno\n" + entry),
        },
    )
    assert (("K10", "varování", "-") in rules(root)) is warns


def test_duplicate_adr_reservation(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        **{
            RES: (
                "| 002 | škálování | použito |",
                "| 002 | škálování | použito |\n| 002 | jiné | rezervováno |",
            )
        },
    )
    found = run(root)
    assert ("K12", "chyba", "ADR 002", "číslo dvakrát") in found


def test_removed_item_whose_idea_returned_is_fine(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        **{
            ROAD: ("| Další | Běží | – | #11 |", "| Další | Vyřazeno | – | #11 |"),
            IDEA: ("| Vybráno → RM-003 |", "| Odloženo (vráceno z RM-003) |"),
        },
    )
    assert not [f for f in run(root) if f[0] == "K3"]


def test_removed_row_uses_the_source_of_its_journal_entry(tmp_path: Path) -> None:
    road = ROADMAP.splitlines(keepends=True)
    row = next(ln for ln in road if ln.startswith("| RM-003 "))
    entries = (
        "2026-01-02 · RM-003 · zařazení · N-001 · koordinátor\n"
        "2026-01-10 · RM-003 · vyřazení · zpráva vlastníka · koordinátor\n"
    )
    root = project(
        tmp_path,
        **{ROAD: (row, ""), JOUR: ("· merge #10 · vlákno\n", "· merge #10 · vlákno\n" + entries)},
    )
    found = [f for f in c.run(c.Project(root, today=date(2026, 1, 10))) if f.rule == "K3"]
    assert [(f.ids, f.where) for f in found] == [("RM-003 N-001", "pamet/roadmapa-zurnal.md")]


def test_removed_item_finding_points_at_the_item(tmp_path: Path) -> None:
    root = project(
        tmp_path, **{ROAD: ("| Další | Běží | – | #11 |", "| Další | Vyřazeno | – | #11 |")}
    )
    found = [f for f in c.run(c.Project(root, today=date(2026, 1, 10))) if f.rule == "K3"]
    assert [(f.ids, f.where) for f in found] == [("RM-003 N-001", "pamet/roadmapa.md:10")]


def test_duplicate_reservation_prints_no_raw_cell(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "examplehost"  # lowercase ASCII, like a host name
    root = project(
        tmp_path,
        **{
            RES: (
                "| audit | 0001 | #10 | použito | – |\n| audit | 0002 |",
                f"| {secret} | 0001 | #10 | použito | – |\n| {secret} | 0001 |",
            )
        },
    )
    c.main(["--root", str(root), "--today", "2026-01-10"])
    out = capsys.readouterr().out
    assert "K12 chyba pamet/xomtra/rezervace.md:6 0001: číslo dvakrát" in out
    assert secret not in out


def test_item_removed_and_added_again_is_no_k3(tmp_path: Path) -> None:
    entry = "2026-01-05 · RM-003 · vyřazení · zpráva vlastníka · koordinátor\n"
    root = project(tmp_path, **{JOUR: ("· merge #10 · vlákno\n", "· merge #10 · vlákno\n" + entry)})
    assert not [f for f in run(root) if f[0] == "K3"]


def test_removed_item_does_not_satisfy_k4(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        **{
            ROAD: ("| benchmark | Plán |", "| benchmark | Vyřazeno |"),
            REG: ("RM-005 | 2026-01-01 |", "RM-005 | 2025-12-01 |"),
        },
    )
    assert ("K4", "chyba", "ADR 002") in rules(root)


def test_removed_item_whose_idea_was_selected_again_is_fine(tmp_path: Path) -> None:
    entry = "2026-01-05 · RM-006 · zařazení · N-001 · koordinátor\n"
    root = project(
        tmp_path,
        **{
            ROAD: (
                "| Další | Běží | – | #11 |\n",
                "| Další | Vyřazeno | – | #11 |\n"
                "| RM-006 | jedna cesta | N-001 | – | infra | S | Další | Běží | – | #12 |\n",
            ),
            IDEA: ("| Vybráno → RM-003 |", "| Vybráno → RM-006 (dříve RM-003) |"),
            JOUR: ("· merge #10 · vlákno\n", "· merge #10 · vlákno\n" + entry),
        },
    )
    assert not [f for f in run(root) if f[0] == "K3"]


def test_idea_linked_only_to_removed_items_is_k3(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        **{
            ROAD: (
                "| Další | Běží | – | #11 |\n",
                "| Další | Vyřazeno | – | #11 |\n"
                "| RM-006 | jedna cesta | N-001 | – | infra | S | Další | Vyřazeno | – | – |\n",
            ),
            IDEA: ("| Vybráno → RM-003 |", "| Vybráno → RM-006 (dříve RM-003) |"),
            JOUR: (
                "· merge #10 · vlákno\n",
                "· merge #10 · vlákno\n2026-01-05 · RM-006 · zařazení · N-001 · koordinátor\n",
            ),
        },
    )
    assert ("K3", "chyba", "RM-003 N-001") in rules(root)


def test_accepted_adr_without_implementation_needs_no_item(tmp_path: Path) -> None:
    change = {
        ROAD: ("| ADR 002 | Plán 4 |", "| ADR 001 | Plán 4 |"),
        REG: (
            "| PŘIJATO, implementace RM-005 | 2026-01-01 |",
            "| PŘIJATO, bez implementace | 2025-12-01 |",
        ),
    }
    assert not [f for f in run(project(tmp_path, **change)) if f[0] == "K4"]


def test_k11_fires_in_the_conditional_table(tmp_path: Path) -> None:
    """Round-3 finding of #240: Podmíněně has no column Odkazy."""
    root = project(
        tmp_path,
        **{
            ROAD: ("| benchmark | Plán |", "| benchmark #12 | Běží |"),
            REG: ("| PŘIJATO, implementace RM-005 |", "| ZAMÍTNUTO |"),
        },
    )
    assert ("K11", "chyba", "RM-005") in rules(root)


def test_index_is_read_for_k7_and_k9(tmp_path: Path) -> None:
    root = project(tmp_path)
    index = tmp_path / "MEMORY.md"
    index.write_text("- RM-009 hotovo\n| úkol | Blokováno |\n", encoding="utf-8")
    found = {(r, s, i) for r, s, i, _ in run(root, index=[index])}
    assert {("K7", "chyba", "RM-009"), ("K9", "varování", "-")} <= found
    assert not [f for f in run(root) if f[0] in ("K7", "K9")]


def test_row_out_of_grammar_is_no_dangling_reference(tmp_path: Path) -> None:
    """A pipe in a code span splits the row; only K8 reports it, not every reference."""
    root = project(tmp_path, **{ROAD: ("| jedna cesta |", "| jedna `a|b` cesta |")})
    found = rules(root)
    assert ("K8", "chyba", "RM-003") in found
    assert not [f for f in found if f[0] == "K7"]


def test_archived_notes_are_not_read(tmp_path: Path) -> None:
    root = project(tmp_path)
    for rel in ("archiv/x/predavaci-poznamka-stara.md", "t/archiv/predavaci-poznamka-b.md"):
        note = root / rel
        note.parent.mkdir(parents=True)
        note.write_text("RM-099\n", encoding="utf-8")
    assert run(root) == []


def test_zapracovano_in_the_section_of_a_shared_file() -> None:
    shared = "# Návrhy\n## ADR 001 – A\n**Zapracováno:** HLD 1\n## ADR 002 – B\ntext\n"
    assert c.zapracovano(shared, 1)
    assert not c.zapracovano(shared, 2)
    assert c.zapracovano("# ADR 003\n> **Zapracováno:** Plán 4\n## Kontext\n", 3)
    # Without a heading of its own, only the header counts, not the rest of the file.
    assert not c.zapracovano("# Návrh\n## Kontext\n**Zapracováno:** HLD 1\n", 4)
    # The header of a file of one ADR counts even when the file has a section for it.
    assert c.zapracovano("# Volba\n**Zapracováno:** HLD 9\n## A. Jiné\n## B. ADR 081 – X\n", 81)
    # ... but in a shared file the header covers none of its ADRs.
    shared_header = "# N\n**Zapracováno:** HLD 1\n## ADR 001 – A\n## ADR 002 – B\n"
    assert not c.zapracovano(shared_header, 1)
    # A heading that only mentions another ADR does not make the file shared.
    cited = "# ADR 001 – A\n**Zapracováno:** HLD 1\n## Souvislosti s ADR 002\n"
    assert c.zapracovano(cited, 1)
    # A heading that cites the ADR before its own section does not hide the section.
    before = (
        "# N\n## Souvislosti s ADR 001\n## ADR 001 – A\n**Zapracováno:** HLD 1\n## ADR 002 – B\n"
    )
    assert c.zapracovano(before, 1)
    # A quoted ADR inside a longer study keeps its own section.
    quoted = (
        "# Rešerše\n## 1. Literatura\n## 5. Návrh\n> ## ADR 062 – M\n> **Zapracováno:** HLD 7\n"
    )
    assert c.zapracovano(quoted, 62)


def test_today_from_the_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = project(tmp_path)
    assert c.main(["--root", str(root), "--today", "2026-01-10"]) == 0
    assert "0 chyb, 0 varování" in capsys.readouterr().out
    c.main(["--root", str(root), "--today", "2026-03-01"])
    assert "K10 varování" in capsys.readouterr().out
