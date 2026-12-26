"""One-off comparison of ADR 145 point 22: the commits measured for Gate beta and main."""
import json
import re
import sys
from pathlib import Path

HOOK = '    now = datetime.fromisoformat(meta["now"])\n'
# the older version has no module for the memory; the runner only sets its limits there
SHIM = (
    '    if not hasattr(tasks, "memory"):\n'
    '        tasks.memory = type("M", (), {"reserve_mib": staticmethod(lambda e: None)})\n'
)
TOLERANCE = 1e-5


def same(a, b):
    if isinstance(a, float) or isinstance(b, float):
        if a is None or b is None:
            return a is b
        return abs(a - b) <= max(abs(a), abs(b)) * (1e-3 if abs(a) < 1e-12 else TOLERANCE)
    return a == b


def parsed(value):
    """A column of JSON text as its values."""
    if isinstance(value, str) and value[:1] in "{[":
        return json.loads(value)
    return value


def differences(a, b, path=""):
    a, b = parsed(a), parsed(b)
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted({*a, *b}):
            if k not in a or k not in b:
                yield f"{path}.{k} only in the {'measured commit' if k in a else 'main'}"
            else:
                yield from differences(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for x, y in zip(a, b, strict=True):
            yield from differences(x, y, f"{path}[]")
    elif not same(a, b):
        yield f"{path} differs"


def findings(old, new):
    old, new = (json.loads(Path(p).read_text()) for p in (old, new))
    out = {}
    assert set(old) == set(new)
    for name in sorted(old):
        a, b = (
            {(r["finding_type"], r["window_days"], r["finding_id"]): r for r in x[name]["finding"]}
            for x in (old, new)
        )
        for kind in sorted({k[0] for k in {*a, *b}}):
            keys = [{k for k in x if k[0] == kind} for x in (a, b)]
            seen = {}
            for k in sorted(keys[0] & keys[1], key=str):
                for d in differences(a[k], b[k]):
                    seen[d] = seen.get(d, 0) + 1
            out[f"{name}: {kind}"] = {
                "measured commit": len(keys[0]), "main": len(keys[1]),
                "only measured commit": len(keys[0] - keys[1]), "only main": len(keys[1] - keys[0]),
                "differences": seen,
            }
    return out


def metrics(old, new):
    texts = [re.sub(r'"seconds\w*": [\d.e-]+', '""', Path(p).read_text()) for p in (old, new)]
    assert len(texts[0]) > 1000
    return {"characters compared": len(texts[0]), "equal": texts[0] == texts[1]}


def holds(result):
    """Only the version of the rule pack and the new column of the time zone may differ."""
    if "equal" in result:
        return result["equal"]
    allowed = {".pack_version differs", ".time_zone only in the main"}
    kinds = {k.split(": ")[1] for k, v in result.items() if v["main"]}
    return kinds == {"anomaly", "change_point", "correlation"} and all(
        not v["only measured commit"] and not v["only main"] and set(v["differences"]) <= allowed
        for v in result.values()
    )


def summary(result):
    """One line for an annotation of the run."""
    if "equal" in result:
        return json.dumps(result)
    out = {}
    for name, v in result.items():
        kind = out.setdefault(name.split(": ")[1], {"households": 0, "columns": []})
        kind["households"] += 1
        for k in ("measured commit", "main", "only measured commit", "only main"):
            kind[k] = kind.get(k, 0) + v[k]
        kind["columns"] = sorted({*kind["columns"], *v["differences"]})
    return json.dumps(out)


if __name__ == "__main__":
    command, *args = sys.argv[1:]
    if command == "runner":
        text = Path(args[0]).read_text()
        assert text.count(HOOK) == 1
        Path(args[1]).write_text(text.replace(HOOK, SHIM + HOOK))
    else:
        result = {"findings": findings, "metrics": metrics}[command](*args)
        print(json.dumps(result, indent=1))
        print(f"::notice title={command}::{summary(result)}", file=sys.stderr)
        sys.exit(not holds(result))
