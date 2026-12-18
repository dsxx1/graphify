"""build_xmod_atlas — EXTRACTED cross-module dependency atlas from graph_refs.json.

extract_with_refs.py resolves calls into sibling business assemblies as edges to
external_method nodes whose source_file is the TARGET module name. This aggregates
those edges across every module that has a graph_refs.json into a precise
module->module call graph (weighted by # of resolved cross-module calls) — the
extracted counterpart to the LLM-depends_on atlas (arm-atlas-graph.json).

  python scripts/build_xmod_atlas.py --root <arm root>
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
    ap.add_argument("--out", default="arm-xmod-atlas")
    args = ap.parse_args()

    dep = Counter()                       # (caller, callee) -> resolved calls
    callers = set()
    callees = Counter()                   # callee -> total incoming
    for refs in sorted(args.root.glob("*/graphify-out/graph_refs.json")):
        module = refs.parent.parent.name
        g = json.loads(refs.read_text(encoding="utf-8"))
        nodes = g.get("nodes", [])
        edges = g.get("links") or g.get("edges") or []
        ext_target = {n["id"]: n.get("source_file")
                      for n in nodes if n.get("node_type") == "external_method"}
        n_x = 0
        for e in edges:
            if e.get("relation") == "calls" and e.get("target") in ext_target:
                callee = ext_target[e["target"]]
                if callee and callee != module:
                    dep[(module, callee)] += 1
                    callees[callee] += 1
                    n_x += 1
        if n_x:
            callers.add(module)

    mods = sorted(set([c for c, _ in dep] + [c for _, c in dep]))
    atlas = {
        "nodes": [{"id": m, "label": m, "node_type": "module",
                   "incoming": callees.get(m, 0)} for m in mods],
        "edges": [{"source": a, "target": b, "relation": "calls", "weight": w}
                  for (a, b), w in dep.most_common()],
        "directed": True,
    }
    (args.root / f"{args.out}.json").write_text(
        json.dumps(atlas, ensure_ascii=False, indent=1), encoding="utf-8")

    lines = ["# АРМ — точный кросс-модульный атлас (из извлечённых вызовов)", "",
             f"Источник: `graph_refs.json` модулей-вызывателей ({len(callers)} с кросс-вызовами). "
             f"Рёбро = число разрешённых вызовов «модуль → метод соседнего модуля».", "",
             "## Ядро по входящим вызовам (на кого опираются)", "",
             "| Модуль-адресат | Входящих вызовов | Зовут из |",
             "|---|---:|---|"]
    incoming_from = defaultdict(list)
    for (a, b), w in dep.most_common():
        incoming_from[b].append(f"{a} ({w})")
    for callee, tot in callees.most_common(15):
        lines.append(f"| **{callee}** | {tot} | {', '.join(incoming_from[callee][:6])} |")
    lines += ["", "## Все рёбра (вызыватель → адресат)", "",
              "| Вызыватель | Адресат | Вызовов |", "|---|---|---:|"]
    for (a, b), w in dep.most_common():
        lines.append(f"| {a} | {b} | {w} |")
    (args.root / f"{args.out}.md").write_text("\n".join(lines), encoding="utf-8")

    print(f"callers: {len(callers)}  edges: {len(dep)}  total cross-calls: {sum(dep.values())}")
    print("top callees:", [f"{m}:{c}" for m, c in callees.most_common(6)])
    print(f"wrote -> {args.out}.json / .md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
