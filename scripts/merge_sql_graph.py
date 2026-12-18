"""merge_sql_graph — fold the embedded-SQL layer into a queryable graph.

extract_embedded_sql.py writes graph_sql.json (sql_table nodes + method->table
edges) NEXT TO each graph.json, non-destructively. The method nodes themselves
live in graph.json, so graph_sql.json is not self-contained for traversal.

This merges graph.json + graph_sql.json -> graph_with_sql.json (a NEW file;
graph.json is never overwritten) so `graphify query --graph graph_with_sql.json`
can walk method -> reads_table/writes_table -> table.

  python scripts/merge_sql_graph.py --src <module dir>
  python scripts/merge_sql_graph.py --root <arm root>
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def merge_one(out_dir: Path) -> tuple[int, int] | None:
    g_path = out_dir / "graph.json"
    s_path = out_dir / "graph_sql.json"
    if not g_path.exists() or not s_path.exists():
        return None
    g = json.loads(g_path.read_text(encoding="utf-8"))
    s = json.loads(s_path.read_text(encoding="utf-8"))
    existing = {n["id"] for n in g.get("nodes", [])}
    added_n = 0
    for n in s.get("nodes", []):
        if n["id"] not in existing:
            g["nodes"].append(n); existing.add(n["id"]); added_n += 1
    links = g.setdefault("links", [])
    sql_links = s.get("links", [])
    links.extend(sql_links)
    out = out_dir / "graph_with_sql.json"
    out.write_text(json.dumps(g, ensure_ascii=False), encoding="utf-8")
    return added_n, len(sql_links)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", type=Path)
    ap.add_argument("--root", type=Path)
    args = ap.parse_args()

    dirs: list[Path] = []
    if args.src:
        dirs = [args.src / "graphify-out"]
    elif args.root:
        dirs = [p.parent for p in sorted(args.root.glob("*/graphify-out/graph.json"))]
    else:
        print("error: pass --src or --root"); return 1

    tot_t = tot_e = mods = 0
    for d in dirs:
        r = merge_one(d)
        if r is None:
            continue
        tables, edges = r
        if edges:
            mods += 1; tot_t += tables; tot_e += edges
            print(f"  {d.parent.name:<18} +{tables} tables  +{edges} edges -> graph_with_sql.json")
    print(f"\nmerged {mods} modules: +{tot_t} table nodes, +{tot_e} method->table edges")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
