"""build_sql_entity_context — per-table context bundles for the data-entity wiki.

Aggregates the method->table edges from every module's graph_sql.json (+ method
labels from graph.json) into one structured bundle per top business table, so a
wiki-writer agent works from facts (who reads/writes it, from which module/method)
instead of searching blind.

  python scripts/build_sql_entity_context.py --root <arm root> --top 24 --out _sql-entity-context.json
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, type=Path)
    ap.add_argument("--top", type=int, default=24)
    ap.add_argument("--out", default="_sql-entity-context.json")
    ap.add_argument("--max-methods", type=int, default=14)
    args = ap.parse_args()

    access = Counter()
    label_of = {}                                   # table_id -> display name
    per_table = defaultdict(lambda: {"reads": 0, "writes": 0,
                                     "modules": Counter(), "methods": []})

    for sql_path in sorted(args.root.glob("*/graphify-out/graph_sql.json")):
        module = sql_path.parent.parent.name
        sql = json.loads(sql_path.read_text(encoding="utf-8"))
        for n in sql.get("nodes", []):
            label_of[n["id"]] = n.get("label", n["id"])
        # method id -> label from the module graph
        g = json.loads((sql_path.parent / "graph.json").read_text(encoding="utf-8"))
        mlabel = {n["id"]: n.get("label", n["id"]) for n in g.get("nodes", [])}
        for e in sql.get("links", []):
            tid = e["target"]
            op = "read" if e["relation"] == "reads_table" else "write"
            access[tid] += 1
            per_table[tid]["reads" if op == "read" else "writes"] += 1
            per_table[tid]["modules"][module] += 1
            per_table[tid]["methods"].append({
                "module": module, "method": mlabel.get(e["source"], "?"),
                "file": e.get("source_file"), "loc": e.get("source_location"),
                "op": op,
            })

    bundles = []
    for tid, _ in access.most_common(args.top):
        d = per_table[tid]
        # keep writers first (more telling), then by module spread
        methods = sorted(d["methods"], key=lambda m: (m["op"] != "write",))[:args.max_methods]
        bundles.append({
            "table": label_of.get(tid, tid.replace("sql_table::", "")),
            "reads": d["reads"], "writes": d["writes"],
            "modules": [m for m, _ in d["modules"].most_common()],
            "methods": methods,
        })

    out_path = args.root / args.out
    out_path.write_text(json.dumps(bundles, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"tables: {len(bundles)}  -> {out_path}")
    for b in bundles[:8]:
        print(f"  {b['table']:<42} r={b['reads']:<4} w={b['writes']:<4} mods={len(b['modules'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
