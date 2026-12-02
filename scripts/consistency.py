"""consistency: cross-checks of the roadmap, ADR register, idea register and plan (ADR 124).

MOST 1.5.0, 4.6: a deterministic script without AI and without network calls. It reads
only the project files named in PATHS and reports; it never changes a file. This part
covers the rules K1, K2, K8 and K11 and the project extension K12 (numbering of the
ADR and idea registers). A finding names only the rule, the severity, file:line and IDs,
never a quote of the files, which are not public. The vocabulary is the Czech one of
the MOST templates 17.13 and 17.14.

Exit code: 0 without errors, 1 with errors, 2 with an error of K11 (blocks the release).
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

DASH = chr(0x2013)  # en dash of the templates
ERR, WARN = "chyba", "varování"
PATHS = {
    "roadmap": "pamet/roadmapa.md",
    "journal": "pamet/roadmapa-zurnal.md",
    "register": "pamet/xomtra/rozhodnuti.md",
    "ideas": "pamet/namety.md",
    "reservations": "pamet/xomtra/rezervace.md",
    "hld": "hld/HLD.md",
    "plan": "hld/plan.md",
}
ADR_STATES = ("NÁVRH", "PŘIJATO", "IMPLEMENTOVÁNO", "ZAMÍTNUTO", "ODLOŽENO", "NAHRAZENO")
ADR_VALID = ("PŘIJATO", "IMPLEMENTOVÁNO")
ADR_GRAMMAR = re.compile(
    r"^(NÁVRH|PŘIJATO, bez implementace|PŘIJATO, implementace RM-\d{3}(, RM-\d{3})*"
    r"|IMPLEMENTOVÁNO|ZAMÍTNUTO|ODLOŽENO|NAHRAZENO ADR .*|REZERVOVÁNO)( \(.*\))?$"
)
ITEM_STATES = ("Plán", "Běží", "Hotovo", "Blokováno", "Vyřazeno", "Nahrazeno")
ITEM_GRAMMAR = re.compile(
    rf"^(Plán|Běží|Hotovo|Hotovo {DASH} čeká na vlastníka|Blokováno|Vyřazeno"
    r"|Nahrazeno \(RM-\d{3}\))( \(.*\))?$"
)
NOTE = re.compile(r"(?<!Nahrazeno) \((?!RM-\d{3}\)$).*\)$")  # a remark in brackets
CLOSED = ("Hotovo", "Vyřazeno", "Nahrazeno")
IDEA_STATES = ("Nový", "Posouzeno", "Vybráno", "Odloženo", "Zamítnuto", "Sloučeno", "Přijatý dluh")
IDEA_INVALID = ("Zamítnuto", "Odloženo", "Přijatý dluh")
NEEDS_ADR = ("hodnota", "analyza", "analyzy", "security")  # never from an owner's order
LATER = ["ID", "Výsledek", "Zdroj", "Vazba", "Štítek", "Náklad", "Stav", "Závisí na", "Odkazy"]
NEAREST = [*LATER[:6], "Horizont", *LATER[6:]]
COND = ["ID", "Výsledek", "Zdroj", "Vazba", "Spouštěč", "Stav"]
REGISTER = ["ADR", "Název", "Stav", "Datum stavu", "Soubor", "Mění", "Roadmapa"]
JOURNAL_FIELDS, ROADMAP_BYTES = 5, 8192  # date, IDs, operation, source, who (17.13); ~8 KB
RM = re.compile(r"\bRM-(\d{3})\b")
RM_RANGE = re.compile(rf"\bRM-(\d{{3}})\s*[{DASH}-]\s*RM-(\d{{3}})\b")
ADR_REF = re.compile(rf"\bADR[ -](\d{{3}})\b((?:\s*(?:,|{DASH}|a)\s*\d{{3}}\b)*)")
DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
HEADER = re.compile(
    r"^Stav k [\d-]{10} \d\d:\d\d( \w+)? · poslední ADR \d{3} · poslední změna RM-\d{3}$"
)
GATE_REF = re.compile(r"\bbod (?:([^\W\d_])|(\d+\.\d+)/)(\d+)\b")  # bod β1, bod 1.0/2
QUOTE = re.compile(r"„[^“]+“|\"[^\"]+\"")
OWNER_NOTE = "nemění HLD, Plán ani výchozí chování"


@dataclass
class Finding:
    rule: str
    severity: str
    where: str
    ids: str
    text: str

    def __str__(self) -> str:
        return f"{self.rule} {self.severity} {self.where} {self.ids}: {self.text}"


@dataclass
class Row:
    where: str
    cells: dict[str, str]
    section: str = ""
    text: str = ""

    def get(self, column: str) -> str:
        return self.cells.get(column, "")


@dataclass
class Entry:
    """A journal entry: date, IDs, operation and the whole line."""

    where: str
    day: str
    ids: set[str]
    op: str
    text: str


@dataclass
class Project:
    root: Path
    idea_prefix: str = "N"
    now_cap: int = 5
    found: list[Finding] = field(default_factory=list)
    items: dict[str, Row] = field(default_factory=dict)
    adrs: dict[int, Row] = field(default_factory=dict)
    ideas: dict[str, Row] = field(default_factory=dict)
    journal: list[Entry] = field(default_factory=list)
    free: int = 0

    def add(self, rule: str, severity: str, where: str, ids: str, text: str) -> None:
        self.found.append(Finding(rule, severity, where, ids, text))

    def read(self, key: str | Path) -> tuple[str, list[str]]:
        name = PATHS.get(str(key), str(key))
        path = self.root / name
        if not path.is_file():
            self.add("K8", ERR, name, "-", "soubor chybí")
            return name, []
        return name, path.read_text(encoding="utf-8").splitlines()

    def idea_ids(self, text: str) -> list[str]:
        return re.findall(rf"\b{re.escape(self.idea_prefix)}-\d{{3}}\b", text)

    def entries(self, rid: str, *ops: str) -> list[Entry]:
        return [e for e in self.journal if rid in e.ids and e.op.startswith(ops)]


def split_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def tables(name: str, lines: list[str]) -> list[tuple[str, list[str], list[Row]]]:
    """Every Markdown table as (section heading, header cells, rows)."""
    out: list[tuple[str, list[str], list[Row]]] = []
    section, i = "", 0
    while i < len(lines):
        if lines[i].startswith("#"):
            section = lines[i].lstrip("#").strip()
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if not (lines[i].startswith("|") and re.match(r"^\|[-| :]+\|$", nxt)):
            i += 1
            continue
        head, rows, i = split_row(lines[i]), [], i + 2
        while i < len(lines) and lines[i].startswith("|"):
            cells = split_row(lines[i])
            row = Row(f"{name}:{i + 1}", dict(zip(head, cells, strict=False)), section, lines[i])
            if len(cells) != len(head):
                row.cells["#shape"] = "x"
            rows.append(row)
            i += 1
        out.append((section, head, rows))
    return out


def rm_ids(text: str) -> set[str]:
    ids = {f"RM-{m}" for m in RM.findall(text)}
    for a, b in RM_RANGE.findall(text):
        ids |= {f"RM-{n:03d}" for n in range(int(a), int(b) + 1)}
    return ids


def adr_ids(text: str) -> set[int]:
    out: set[int] = set()
    for first, rest in ADR_REF.findall(text):
        out |= {int(first), *(int(n) for n in re.findall(r"\d{3}", rest))}
        for a, b in re.findall(rf"(\d{{3}})\s*{DASH}\s*(\d{{3}})", first + rest):
            out |= set(range(int(a), int(b) + 1))
    return out


def state(row: Row, states: tuple[str, ...]) -> str:
    return next((s for s in states if row.get("Stav").startswith(s)), "")


def adr_state(row: Row) -> str:
    return state(row, (*ADR_STATES, "REZERVOVÁNO"))


def gates(lines: list[str]) -> dict[str, set[int]]:
    """Numbered criteria under each heading 'Gate X' of the plan."""
    out: dict[str, set[int]] = {}
    gate = ""
    for ln in lines:
        if ln.startswith("#"):
            m = re.search(r"Gate (\S+)", ln)
            gate = m.group(1).strip("(),") if m else ""
        elif gate and (m := re.match(r"^(\d+)\. ", ln)):
            out.setdefault(gate, set()).add(int(m.group(1)))
    return out


def grammar(p: Project, row: Row, tag: str, rule: re.Pattern[str], chapter: str) -> None:
    if not rule.match(row.get("Stav")):
        p.add("K8", ERR, row.where, tag, f"stav není z výčtu {chapter}")
    elif NOTE.search(row.get("Stav")):
        p.add("K8", WARN, row.where, tag, "stav nese poznámku (patří do Odkazů nebo ADR)")


def load_roadmap(p: Project) -> None:
    name, lines = p.read("roadmap")
    if lines and not any(HEADER.match(ln) for ln in lines[:5]):
        p.add("K8", ERR, f"{name}:2", "-", "hlavička Stav k … neodpovídá 17.13")
    if len("\n".join(lines).encode()) > ROADMAP_BYTES:
        p.add("K8", WARN, name, "-", "roadmapa je větší než ~8 KB")
    nearest = ""
    for section, head, rows in tables(name, lines):
        cond = section.startswith("Podmíněně")
        nearest = nearest or ("" if cond else section)
        if head != (COND if cond else NEAREST if section == nearest else LATER):
            p.add("K8", ERR, rows[0].where if rows else name, "-", "sloupce neodpovídají 17.13")
        for row in rows:
            rid = row.get("ID")
            if not re.fullmatch(r"RM-\d{3}", rid) or "#shape" in row.cells:
                tag = rid if re.fullmatch(r"RM-\d{3}", rid) else "-"  # never a raw cell
                p.add("K8", ERR, row.where, tag, "řádek neodpovídá gramatice 17.13")
                continue
            if rid in p.items:
                p.add("K8", ERR, row.where, rid, "ID není jedinečné")
            p.items[rid] = row
            grammar(p, row, rid, ITEM_GRAMMAR, "4.6")
            if "Horizont" in row.cells and row.get("Horizont") not in ("Teď", "Další"):
                p.add("K8", ERR, row.where, rid, "horizont není z výčtu")


def load_journal(p: Project) -> None:
    name, lines = p.read("journal")
    for i, ln in enumerate(lines, 1):
        if not DATE.match(ln):
            continue
        parts = ln.split(" · ")
        if len(parts) < JOURNAL_FIELDS:
            p.add("K8", ERR, f"{name}:{i}", "-", "záznam žurnálu nemá 5 polí 17.13")
        if len(parts) >= JOURNAL_FIELDS - 2:
            p.journal.append(Entry(f"{name}:{i}", parts[0][:10], rm_ids(parts[1]), parts[2], ln))


def load_register(p: Project) -> None:
    name, lines = p.read("register")
    for _, head, rows in tables(name, lines):
        if head[:1] != ["ADR"]:
            continue
        if head != REGISTER:
            p.add("K8", ERR, rows[0].where if rows else name, "-", "sloupce neodpovídají 17.14")
        for row in rows:
            num = row.get("ADR")
            if not re.fullmatch(r"\d{3}", num):
                p.add("K8", ERR, row.where, "-", "číslo není NNN (jeden řádek na ADR)")
                continue
            if int(num) in p.adrs:
                p.add("K8", ERR, row.where, f"ADR {num}", "číslo není jedinečné")
            p.adrs[int(num)] = row
            grammar(p, row, f"ADR {num}", ADR_GRAMMAR, "4.2")
            file = row.get("Soubor").strip("`")
            if adr_state(row) != "REZERVOVÁNO" and not (file and (p.root / file).is_file()):
                p.add("K8", ERR, row.where, f"ADR {num}", "soubor ADR chybí")
    free = [m.group(1) for ln in lines if (m := re.search(r"Další volné číslo: \**(\d{3})", ln))]
    p.free = int(free[0]) if free else 0
    if p.adrs and p.free != max(p.adrs) + 1:
        p.add("K12", ERR, name, "-", "Další volné číslo neodpovídá rejstříku")


def load_ideas(p: Project) -> None:
    name, lines = p.read("ideas")
    files = [(name, lines)]
    files += [p.read(f.relative_to(p.root)) for f in sorted(p.root.glob("archiv/namety-*.md"))]
    for file, text in files:
        for _, _, rows in tables(file, text):
            for row in rows:
                iid = row.get("ID")
                if not re.fullmatch(rf"{re.escape(p.idea_prefix)}-\d{{3}}", iid):
                    continue
                if iid in p.ideas:
                    p.add("K12", ERR, row.where, iid, "ID námětu není jedinečné")
                if not state(row, IDEA_STATES):
                    p.add("K12", WARN, row.where, iid, "stav námětu není z výčtu 4.5")
                p.ideas[iid] = row


def source_records(p: Project, src: str, is_open: bool) -> list[tuple[str, str]]:
    """Problems of ADR and idea sources (K1, K2)."""
    bad = []
    for n in sorted(adr_ids(src)):
        st = adr_state(p.adrs[n]) if n in p.adrs else ""
        if not st:
            bad.append(("K1", f"zdroj ADR {n:03d} není v rejstříku"))
        elif st not in ADR_VALID:
            bad.append(("K2" if is_open else "K1", f"zdroj ADR {n:03d} je ve stavu {st}"))
    for iid in p.idea_ids(src):
        idea = p.ideas.get(iid)
        st = state(idea, IDEA_STATES) if idea else ""
        if st in IDEA_INVALID:
            bad.append(("K2" if is_open else "K1", f"zdroj {iid} je ve stavu {st}"))
        elif st != "Vybráno" or (idea and adr_ids(idea.get("Stav"))):
            bad.append(("K1", f"zdroj {iid} není Vybráno bez ADR"))
    return bad


def source_other(
    p: Project, rid: str, row: Row, plan_gates: dict[str, set[int]]
) -> list[tuple[str, str]] | None:
    """Problems of gate, bug, debt budget and owner's order sources; None without one."""
    src, bad, known = row.get("Zdroj"), [], False
    for letter, number, n in GATE_REF.findall(src):
        known, gate = True, letter or number
        if int(n) not in plan_gates.get(gate, set()):
            bad.append(("K1", "kritérium brány v Plánu neexistuje"))
    if re.search(r"\b(issue|chyba) #\d+|rozpočet.*revize \d{4}-", src):
        known = True
    if "pokyn vlastníka" in src:
        known = True
        quoted = [  # one entry for this order: no range, its date, a quote, the sentence
            e
            for e in p.entries(rid, "zařazení")
            if OWNER_NOTE in e.text
            and QUOTE.search(e.text)
            and not RM_RANGE.search(e.text.split(" · ")[1])
            and DATE.search(src)
            and all(d in e.text for d in DATE.findall(src))
        ]
        if not quoted:
            bad.append(("K1", "pokyn vlastníka bez záznamu v žurnálu (citace, věta 4.6)"))
        if row.get("Štítek") in NEEDS_ADR:
            bad.append(("K1", "štítek u pokynu vlastníka vyžaduje ADR"))
    return bad if known else None


def check_sources(p: Project, plan: list[str]) -> None:
    """K1, K2 and K11 for every item."""
    plan_gates = gates(plan)
    for rid, row in p.items.items():
        st, src = state(row, ITEM_STATES), row.get("Zdroj")
        bad = source_records(p, src, st not in CLOSED)
        if row.section.startswith("Podmíněně"):
            bad += [] if adr_ids(src) else [("K1", "zdroj v Podmíněně musí být ADR")]
        else:
            other = source_other(p, rid, row, plan_gates)
            bad += other or []
            if other is None and not (adr_ids(src) or p.idea_ids(src)):
                bad.append(("K1", "položka nemá rozpoznatelný zdroj"))
        for rule, why in bad:
            p.add(rule, ERR, row.where, rid, why)
        if bad and st in ("Běží", "Hotovo") and re.search(r"#\d+", row.get("Odkazy")):
            p.add("K11", ERR, row.where, rid, "implementace bez platného zdroje")


def check_items(p: Project) -> None:
    """K8: closing entries, the cap of Teď and rows gone without a journal entry."""
    for rid, row in p.items.items():
        finished = state(row, ITEM_STATES) == "Hotovo" and "čeká" not in row.get("Stav")
        if finished and not p.entries(rid, "uzavření"):
            p.add("K8", ERR, row.where, rid, "Hotovo bez záznamu uzavření v žurnálu")
    now = [r for r in p.items.values() if r.get("Horizont") == "Teď" and not state(r, CLOSED)]
    if len(now) > p.now_cap:
        p.add("K8", ERR, PATHS["roadmap"], "-", f"Teď {len(now)} nad stropem {p.now_cap}")
    for e in p.journal:
        if not e.op.startswith("zařazení"):
            continue
        for rid in sorted(e.ids - set(p.items)):
            done = [x.day for x in p.entries(rid, "uzavření")]
            packed = bool(done) and any(x.day >= min(done) for x in p.entries(rid, "komprese"))
            if not (p.entries(rid, "vyřazení", "nahrazení") or packed):
                p.add("K8", ERR, e.where, rid, "položka zmizela bez vyřazení nebo komprese")


def run(p: Project) -> list[Finding]:
    _, plan = p.read("plan")
    load_roadmap(p)
    load_journal(p)
    load_register(p)
    load_ideas(p)
    check_sources(p, plan)
    check_items(p)
    return p.found


def order(f: Finding) -> tuple[str, str, int]:
    file, _, line = f.where.rpartition(":")
    return (f.rule, file, int(line)) if line.isdigit() else (f.rule, f.where, 0)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="MOST 4.6 consistency check (ADR 124)")
    ap.add_argument("--root", type=Path, required=True, help="the project's shared folder")
    ap.add_argument("--idea-prefix", default="N", help="N for N-NNN (ADR 124), NM in MOST")
    ap.add_argument("--now-cap", type=int, default=5, help="cap of the horizon Teď")
    a = ap.parse_args(argv)
    p = Project(a.root, a.idea_prefix, a.now_cap)
    found = sorted(run(p), key=order)
    for f in found:
        print(f)
    errors = [f for f in found if f.severity == ERR]
    print(f"{len(errors)} chyb, {len(found) - len(errors)} varování")
    if any(f.rule == "K11" for f in errors):
        return 2
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
