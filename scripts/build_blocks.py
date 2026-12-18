"""build_blocks — decompose a large graphify graph.json into per-domain blocks.

Reads a blocks.yaml ruleset and an existing graph.json (the source of truth),
assigns every node to exactly one block by matching its source_file path against
ordered rules (first match wins), then writes per-block subgraphs + tree HTML,
an atlas graph (blocks as nodes, cross-block edges as links), a human index.md,
and a coverage report listing whatever fell into the fallback block.

Slicing the existing graph (not re-extracting) is instant and preserves the
calls/rationale layers; edges that cross block boundaries become atlas links.

Usage:
  python scripts/build_blocks.py --graph <graph.json> --config <blocks.yaml> [--out <dir>]
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

# Avoid UnicodeEncodeError when printing Cyrillic to a cp1251 Windows console.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import yaml  # PyYAML, present in the venv

# Reuse graphify's own tree renderer so blocks look identical to a full graph.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from graphify.tree_html import write_tree_html  # noqa: E402


def _norm(path: str) -> str:
    """Normalize a source_file path for matching: backslashes -> slashes."""
    return (path or "").replace("\\", "/")


def assign_block(path: str, blocks: list[dict], fallback: str) -> str:
    """Return the name of the first block whose rules match `path`.

    A block matches if any of its `match` substrings is present (case-insensitive)
    and none of its `exclude` substrings is present. Unmatched -> fallback.
    """
    p = _norm(path).casefold()
    if not p:
        return fallback
    for blk in blocks:
        excludes = [e.casefold() for e in blk.get("exclude", [])]
        if any(e in p for e in excludes):
            continue
        if any(m.casefold() in p for m in blk.get("match", [])):
            return blk["name"]
    return fallback


def slug(name: str) -> str:
    """Filesystem-safe folder name for a block (keeps Cyrillic, strips separators)."""
    out = []
    for ch in name:
        if ch in '/\\:*?"<>|':
            out.append("_")
        else:
            out.append(ch)
    return "".join(out).strip() or "block"


def split_nodes_by_path(nodes: list[dict], target: int, max_depth: int) -> list[tuple[str, list[dict]]]:
    """Recursively split an oversize node list into <=target leaves by path prefix.

    Groups by the source_file segment at increasing depth until each group fits
    `target` or `max_depth` is reached. Returns [(prefix_label, [nodes]), ...].
    A folder with no finer structure that is still oversize stays as one leaf.
    """
    def rec(group: list[dict], depth: int, label: str) -> list[tuple[str, list[dict]]]:
        if len(group) <= target or depth >= max_depth:
            return [(label or "(root)", group)]
        buckets: dict[str, list[dict]] = defaultdict(list)
        for n in group:
            parts = _norm(n.get("source_file", "")).split("/")
            seg = parts[depth] if len(parts) > depth else "(file)"
            buckets[seg].append(n)
        if len(buckets) <= 1:
            only = next(iter(buckets))
            return rec(group, depth + 1, f"{label}/{only}".strip("/") if label else only)
        out: list[tuple[str, list[dict]]] = []
        for seg, g in sorted(buckets.items()):
            out.extend(rec(g, depth + 1, f"{label}/{seg}" if label else seg))
        return out
    return rec(nodes, 0, "")


def main() -> int:
    ap = argparse.ArgumentParser(description="Decompose graph.json into domain blocks")
    ap.add_argument("--graph", required=True, type=Path)
    ap.add_argument("--config", required=True, type=Path)
    ap.add_argument("--out", type=Path, default=None,
                    help="output dir (default: <graph dir>/blocks)")
    ap.add_argument("--max-children", type=int, default=400,
                    help="cap children per tree node (default 400)")
    ap.add_argument("--split-oversize", action="store_true",
                    help="recursively split blocks larger than target into sub-blocks by path segment")
    ap.add_argument("--max-split-depth", type=int, default=4,
                    help="max path-segment depth when splitting oversize blocks (default 4)")
    args = ap.parse_args()

    graph_path: Path = args.graph
    out_dir: Path = args.out or (graph_path.parent / "blocks")
    out_dir.mkdir(parents=True, exist_ok=True)

    cfg = yaml.safe_load(args.config.read_text(encoding="utf-8"))
    blocks: list[dict] = cfg["blocks"]
    fallback: str = cfg.get("fallback_block", "_прочее")
    target: int = int(cfg.get("target_block_nodes", 2500))

    data = json.loads(graph_path.read_text(encoding="utf-8"))
    nodes = data["nodes"]
    edge_key = "links" if "links" in data else "edges"
    edges = data[edge_key]
    directed = bool(data.get("directed", False))

    # 1) Assign every node to a block, by its source_file.
    node_block: dict[str, str] = {}
    block_nodes: dict[str, list[dict]] = defaultdict(list)
    file_block: dict[str, str] = {}  # for the coverage report (per distinct file)
    for n in nodes:
        b = assign_block(n.get("source_file", ""), blocks, fallback)
        node_block[n["id"]] = b
        block_nodes[b].append(n)
        sf = _norm(n.get("source_file", ""))
        if sf:
            file_block[sf] = b

    # 2) Classify edges: intra-block (kept in the block subgraph) vs cross-block
    #    (aggregated into atlas links). Endpoints missing from the node set are
    #    skipped (e.g. external import targets without their own node).
    block_edges: dict[str, list[dict]] = defaultdict(list)
    atlas_w: Counter = Counter()              # (src_block, tgt_block) -> count
    atlas_rel: dict[tuple, Counter] = defaultdict(Counter)
    cross_total = 0
    for e in edges:
        sb = node_block.get(e.get("source"))
        tb = node_block.get(e.get("target"))
        if sb is None or tb is None:
            continue
        if sb == tb:
            block_edges[sb].append(e)
        else:
            atlas_w[(sb, tb)] += 1
            atlas_rel[(sb, tb)][e.get("relation", "?")] += 1
            cross_total += 1

    # 3) Write each block: graph.json (same schema) + GRAPH_TREE.html.
    all_block_names = [b["name"] for b in blocks] + [fallback]
    summary: list[dict] = []
    for name in all_block_names:
        bn = block_nodes.get(name, [])
        if not bn:
            continue
        be = block_edges.get(name, [])
        bslug = slug(name)
        bdir = out_dir / bslug
        bdir.mkdir(parents=True, exist_ok=True)
        gjson = {"nodes": bn, edge_key: be, "directed": directed}
        gpath = bdir / "graph.json"
        gpath.write_text(json.dumps(gjson, ensure_ascii=False), encoding="utf-8")

        oversize = len(bn) > target
        do_split = oversize and args.split_oversize
        html_ok = False
        sub_count = 0
        if do_split:
            # 2nd level: split this block into <=target sub-blocks by path, each
            # with its own graph.json + tree, listed in <block>/index.md.
            leaves = split_nodes_by_path(bn, target, args.max_split_depth)
            sub_rows = []
            for label, lnodes in sorted(leaves, key=lambda kv: -len(kv[1])):
                ids = {n["id"] for n in lnodes}
                ledges = [e for e in be if e.get("source") in ids and e.get("target") in ids]
                lslug = slug(label)
                ldir = bdir / lslug
                ldir.mkdir(parents=True, exist_ok=True)
                lpath = ldir / "graph.json"
                lpath.write_text(json.dumps({"nodes": lnodes, edge_key: ledges, "directed": directed},
                                            ensure_ascii=False), encoding="utf-8")
                lhtml = False
                try:
                    write_tree_html(graph_path=lpath, output_path=ldir / "GRAPH_TREE.html",
                                    max_children=args.max_children, project_label=f"{name} / {label}")
                    lhtml = True
                except Exception as exc:
                    print(f"[warn] sub-tree failed for '{name}/{label}': {exc}", file=sys.stderr)
                sub_rows.append((label, lslug, len(lnodes), len(ledges), lhtml))
            sub_count = len(sub_rows)
            sidx = [f"# {name} — под-блоки (2-й уровень)", "",
                    f"Блок крупнее ориентира ({len(bn)} узлов) — разбит на {sub_count} под-блоков по структуре папок.", "",
                    "| Под-блок | Узлов | Связей | Открыть |", "|---|---:|---:|---|"]
            for label, lslug, ln, le, lhtml in sub_rows:
                t = f"[дерево]({lslug}/GRAPH_TREE.html)" if lhtml else "—"
                flag = " ⚠️" if ln > target else ""
                sidx.append(f"| `{label}`{flag} | {ln} | {le} | {t} · [graph]({lslug}/graph.json) |")
            (bdir / "index.md").write_text("\n".join(sidx), encoding="utf-8")
        else:
            try:
                write_tree_html(
                    graph_path=gpath,
                    output_path=bdir / "GRAPH_TREE.html",
                    max_children=args.max_children,
                    project_label=name,
                )
                html_ok = True
            except Exception as exc:  # tree render must never abort the whole run
                html_ok = False
                print(f"[warn] tree html failed for '{name}': {exc}", file=sys.stderr)
        summary.append({
            "name": name, "slug": bslug,
            "nodes": len(bn), "edges": len(be),
            "oversize": oversize, "html": html_ok,
            "split": do_split, "sub_count": sub_count,
        })

    # 4) Atlas graph (blocks as nodes, cross-block edges as weighted links).
    atlas_nodes = [
        {"id": s["name"], "label": s["name"], "node_type": "block",
         "node_count": s["nodes"], "edge_count": s["edges"]}
        for s in summary
    ]
    atlas_edges = [
        {"source": a, "target": b, "relation": "cross", "weight": w,
         "by_relation": dict(atlas_rel[(a, b)])}
        for (a, b), w in atlas_w.most_common()
    ]
    (out_dir / "_atlas").mkdir(exist_ok=True)
    (out_dir / "_atlas" / "graph.json").write_text(
        json.dumps({"nodes": atlas_nodes, "edges": atlas_edges, "directed": True},
                   ensure_ascii=False, indent=2),
        encoding="utf-8")

    # 5) Human index.md — the level-0 entry point.
    summary_sorted = sorted(summary, key=lambda s: -s["nodes"])
    # top cross-block connections per block (outgoing)
    out_links: dict[str, list[str]] = defaultdict(list)
    for (a, b), w in atlas_w.most_common():
        if len(out_links[a]) < 3:
            out_links[a].append(f"{b} ({w})")

    lines = ["# Атлас модуля — карта блоков", ""]
    lines.append(f"Источник: `{graph_path.name}` · "
                 f"{len(nodes)} узлов / {len(edges)} связей · "
                 f"{len(summary)} блоков · {cross_total} кросс-блочных связей.")
    lines.append("")
    lines.append("| Блок | Узлов | Внутр. связей | Главные связи с | Открыть |")
    lines.append("|---|---:|---:|---|---|")
    for s in summary_sorted:
        flag = " ⚠️>target" if s["oversize"] else ""
        links = ", ".join(out_links.get(s["name"], [])) or "—"
        if s.get("split"):
            tree = f"[{s['sub_count']} под-блоков]({s['slug']}/index.md)"
        elif s["html"]:
            tree = f"[дерево]({s['slug']}/GRAPH_TREE.html)"
        else:
            tree = "—"
        lines.append(f"| **{s['name']}**{flag} | {s['nodes']} | {s['edges']} | "
                     f"{links} | {tree} · [graph]({s['slug']}/graph.json) |")
    lines.append("")
    lines.append("> ⚠️>target — блок крупнее ориентира `target_block_nodes`, "
                 "стоит дробить или уточнить правила в `blocks.yaml`.")
    (out_dir / "index.md").write_text("\n".join(lines), encoding="utf-8")

    # 6) Coverage report — what landed in the fallback block (files to triage).
    rep = ["# Отчёт охвата блоков", ""]
    fb_files = sorted({f for f, b in file_block.items() if b == fallback})
    fb_nodes = len(block_nodes.get(fallback, []))
    rep.append(f"Несопоставлено (`{fallback}`): **{fb_nodes} узлов**, "
               f"**{len(fb_files)} файлов**.")
    rep.append("")
    if fb_files:
        rep.append("## Файлы в fallback (уточни правила в blocks.yaml)")
        for f in fb_files:
            rep.append(f"- {f}")
    (out_dir / "BLOCKS_REPORT.md").write_text("\n".join(rep), encoding="utf-8")

    # Console summary (ASCII-safe counts; full detail is in the .md files).
    print(f"blocks: {len(summary)} | nodes assigned: {len(nodes)} | "
          f"cross-block edges: {cross_total}")
    print(f"fallback '{fallback}': {fb_nodes} nodes / {len(fb_files)} files")
    oversize = [s for s in summary if s["oversize"]]
    if oversize:
        print("oversize blocks (> target {}):".format(target))
        for s in sorted(oversize, key=lambda s: -s["nodes"]):
            print(f"  {s['nodes']:6d}  {s['slug']}")
    print(f"\nwrote -> {out_dir}")
    print("  index.md (atlas) · BLOCKS_REPORT.md (coverage) · <block>/GRAPH_TREE.html")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
