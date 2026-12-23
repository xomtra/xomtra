"""Writes the synthetic sources as JSON lines: ``<out>/<source>/<table>.jsonl``."""

import argparse
import json
from pathlib import Path

from spike.synth import Shape, make


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=Shape.seed)
    parser.add_argument("--clients", type=int, default=Shape.clients)
    parser.add_argument("--days", type=int, default=Shape.days)
    args = parser.parse_args()
    for source, tables in make(Shape(args.seed, args.clients, args.days)).items():
        folder = args.out / source
        folder.mkdir(parents=True, exist_ok=True)
        for name, rows in tables.items():
            with (folder / f"{name}.jsonl").open("w", encoding="utf-8") as file:
                file.writelines(json.dumps(row) + "\n" for row in rows)
            print(f"{source}/{name}: {len(rows)} rows")


if __name__ == "__main__":
    main()
