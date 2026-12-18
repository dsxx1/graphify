"""extract_embedded_sql — link VB methods to the DB tables they touch.

The ARM data layer issues NO stored procedures (CommandType.StoredProcedure = 0
across the whole codebase). Instead ~9,900 SQL queries are built as string
literals in VB and run through a 1C-style wrapper (`tran.ВЫБРАТЬ(...)`, called
6,300+ times). Roslyn captures the *call* but the SQL *inside the string* is
opaque text, so the graph has no "method -> table" edges.

This script closes that gap WITHOUT touching the SQL Server (read-only by design
— it only parses source we already have):

  1. Load a module's existing graph.json (node_link) → index method/sub/property
     nodes per file by start line (so SQL can be attributed to the enclosing
     method by line, reusing the graph's own boundaries — exact, mergeable ids).
  2. Scan every .vb file for SQL string literals (wrapper-call args AND any inline
     SQL literal), reconstructing `"..." & "..."` concatenation runs.
  3. Parse each SQL run → operation (read/write) + referenced table names
     (T-SQL + Cyrillic 1C identifiers: РН_/РС_/Спр_/Док_…, dbo./[brackets]).
  4. Emit additive `sql_table` nodes + `reads_table`/`writes_table` links into a
     separate graph_sql.json (NON-destructive — existing graph.json untouched).

Single module:
  python scripts/extract_embedded_sql.py --src <module dir>
Whole corpus + roll-up:
  python scripts/extract_embedded_sql.py --root <arm root> --rollup _АРМ-sql-map
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

EXCLUDE_DIRS = {"bin", "obj", "graphify-out", "My Project", ".vs", "Resources", "packages"}
METHOD_TYPES = {"function", "sub", "property", "constructor", "method"}

# VB string literals: plain "..." (with "" escape) and interpolated $"...".
_STR_RE = re.compile(r'\$?"(?:[^"]|"")*"')
# Glue that still means "same concatenated string": whitespace, &, _ (line cont), $.
_GLUE_RE = re.compile(r'^[\s&_\$]*$')

# A literal run is SQL if it opens with DML/CTE or carries a FROM/INTO/UPDATE/JOIN
# clause with an identifier after it.
_SQL_START_RE = re.compile(r'^\s*(select|insert|update|delete|merge|with)\b', re.IGNORECASE)
# identifier: up to 3 dotted parts (db.schema.table), each optionally bracketed.
# Starts with a letter/underscore — NOT '#', so transient #temp tables are skipped.
_IDENT = r'\[?[A-Za-z_Ѐ-ӿ][\wЀ-ӿ]*\]?(?:\.\[?[\wЀ-ӿ]+\]?){0,2}'
_CLAUSE_RE = re.compile(
    r'\b(from|join|into|update|delete\s+from)\s+(' + _IDENT + r')', re.IGNORECASE)
_DELETE_RE = re.compile(r'\bdelete\s+(' + _IDENT + r')\s+(where|;|$)', re.IGNORECASE)
# CTE / derived-table aliases that look like tables but aren't:
#   WITH x AS (...) , y AS (...)        -> x, y
#   ... ) [AS] alias                    -> alias (subquery/derived aliases: w1, el…)
_CTE_RE = re.compile(r'(?:\bwith|,)\s+([A-Za-z_]\w*)\s+as\s*\(', re.IGNORECASE)
_ALIAS_RE = re.compile(r'\)\s*(?:as\s+)?([A-Za-z_]\w*)', re.IGNORECASE)
# SQL keywords + English prose stopwords that are never real table names.
_NOT_TABLE = {"select", "from", "where", "set", "values", "into", "join", "on",
              "as", "with", "top", "and", "or", "inner", "left", "right", "outer",
              "group", "order", "by", "having", "union", "exists", "case",
              "the", "a", "an", "table", "dual", "distinct"}
# SQL Server system catalog / metadata — real but not business data; dropped.
_SYS_EXACT = {"fn_listextendedproperty", "sysobjects", "syscolumns", "sysindexes"}


def collect_vb(src: Path) -> list[Path]:
    out = []
    for p in src.rglob("*.vb"):
        if p.is_file() and not any(part in EXCLUDE_DIRS for part in p.relative_to(src).parts[:-1]):
            out.append(p)
    return out


def _norm_rel(p: str) -> str:
    return p.replace("\\", "/").lstrip("./").lower()


def index_methods(graph: dict, src: Path):
    """Return {rel_file -> sorted [(start_line, node_id)]} and {rel_file -> file_node_id}."""
    by_file: dict[str, list[tuple[int, str]]] = defaultdict(list)
    file_node: dict[str, str] = {}
    for n in graph.get("nodes", []):
        sf = n.get("source_file")
        if not sf:
            continue
        rel = _norm_rel(sf)
        nt = n.get("node_type")
        if nt == "file":
            file_node[rel] = n["id"]
            continue
        if nt in METHOD_TYPES:
            loc = n.get("source_location") or ""
            m = re.match(r"L(\d+)", str(loc))
            if m:
                by_file[rel].append((int(m.group(1)), n["id"]))
    for rel in by_file:
        by_file[rel].sort()
    return by_file, file_node


def merge_runs(text: str):
    """Yield (line_no, run_text) for maximal runs of string literals joined only
    by concatenation glue. `text` is the whole file; line_no is 1-based start."""
    lits = []
    for m in _STR_RE.finditer(text):
        s = m.group(0)
        inner = s[2:-1] if s.startswith('$"') else s[1:-1]
        inner = inner.replace('""', '"')
        lits.append((m.start(), m.end(), inner))
    if not lits:
        return
    line_of = []  # prefix line numbers
    run_start_idx = 0
    cur = lits[0][2]
    cur_pos = lits[0][0]
    for i in range(1, len(lits)):
        gap = text[lits[i - 1][1]:lits[i][0]]
        if _GLUE_RE.match(gap):
            cur += " " + lits[i][2]
        else:
            yield text.count("\n", 0, cur_pos) + 1, cur
            cur = lits[i][2]
            cur_pos = lits[i][0]
    yield text.count("\n", 0, cur_pos) + 1, cur


def _clean_table(raw: str, exclude: set[str]) -> str | None:
    segs = [s.strip().strip("[]").strip() for s in raw.strip().strip(";,").split(".")]
    segs = [s for s in segs if s]
    if not segs:
        return None
    low = [s.lower() for s in segs]
    # db.schema.table → table: drop everything up to & including dbo, else keep
    # the last segment of a 3-part name; preserve 2-part 1C virtuals (.Остатки).
    if "dbo" in low:
        i = low.index("dbo")
        segs = segs[i + 1:]
    elif len(segs) == 3:
        segs = segs[2:]
    if not segs:
        return None
    base = segs[0]
    bl = base.lower()
    if base.startswith("@") or base.startswith("("):
        return None
    if bl in _NOT_TABLE or bl in exclude or bl in _SYS_EXACT:
        return None
    if bl.startswith("sys") or bl.startswith("information_schema"):
        return None
    if not re.match(r'^[A-Za-z_Ѐ-ӿ]', base):
        return None
    # 1-2 letter latin token (+ optional digit), no underscore = subquery/CTE
    # alias (w1, el, t, p1…); real 1C tables are Cyrillic or prefixed PascalCase.
    if base.isascii() and re.match(r'^[A-Za-z]{1,2}\d?$', base):
        return None
    return ".".join(segs)


def parse_sql(run: str):
    """Return (op, [tables]) if run is SQL, else None. op in read|write."""
    if not (_SQL_START_RE.search(run) or _CLAUSE_RE.search(run)):
        return None
    head = _SQL_START_RE.match(run.strip())
    kw = head.group(1).lower() if head else "select"
    op = "read" if kw in ("select", "with") else "write"
    # per-run exclusion: CTE names + subquery/derived-table aliases
    exclude = {m.group(1).lower() for m in _CTE_RE.finditer(run)}
    exclude |= {m.group(1).lower() for m in _ALIAS_RE.finditer(run)}
    tables = []
    for m in _CLAUSE_RE.finditer(run):
        clause = m.group(1).lower()
        name = _clean_table(m.group(2), exclude)
        if name:
            tables.append(name)
            # writes target the table after into/update/delete from
            if clause in ("into", "update", "delete from"):
                op = "write"
    for m in _DELETE_RE.finditer(run):
        name = _clean_table(m.group(1), exclude)
        if name:
            tables.append(name); op = "write"
    # dedup, preserve order
    seen = set(); uniq = []
    for t in tables:
        k = t.lower()
        if k not in seen:
            seen.add(k); uniq.append(t)
    return (op, uniq) if uniq else None


def enclosing(by_file, rel, line):
    methods = by_file.get(rel)
    if not methods:
        return None
    lo, best = 0, None
    for ml, nid in methods:
        if ml <= line:
            best = nid
        else:
            break
    return best


def extract_module(src: Path, graph_path: Path):
    graph = json.loads(graph_path.read_text(encoding="utf-8"))
    by_file, file_node = index_methods(graph, src)

    table_label: dict[str, str] = {}     # lower -> first-seen original casing
    table_access = Counter()             # lower -> count
    table_ops = defaultdict(Counter)     # lower -> {read,write}
    edges = []                           # (method_id, table_id, op, rel_file, line)
    edge_seen = set()
    sql_runs = 0
    unattributed = 0

    for vb in collect_vb(src):
        rel = _norm_rel(str(vb.relative_to(src)))
        try:
            text = vb.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line, run in merge_runs(text):
            parsed = parse_sql(run)
            if not parsed:
                continue
            op, tables = parsed
            sql_runs += 1
            holder = enclosing(by_file, rel, line) or file_node.get(rel)
            if holder is None:
                unattributed += 1
            for t in tables:
                k = t.lower()
                table_label.setdefault(k, t)
                table_access[k] += 1
                table_ops[k][op] += 1
                if holder is None:
                    continue
                tid = "sql_table::" + k
                rel_kind = "reads_table" if op == "read" else "writes_table"
                key = (holder, tid, rel_kind)
                if key in edge_seen:
                    continue
                edge_seen.add(key)
                edges.append({
                    "relation": rel_kind, "confidence": "EXTRACTED",
                    "source_file": rel, "source_location": f"L{line}", "weight": 1,
                    "source": holder, "target": tid, "confidence_score": 1.0,
                })

    nodes = [{
        "id": "sql_table::" + k, "label": table_label[k], "node_type": "sql_table",
        "file_type": "data", "source_file": None, "source_location": None,
        "_origin": "embedded_sql", "access_count": table_access[k],
        "reads": table_ops[k]["read"], "writes": table_ops[k]["write"],
    } for k in sorted(table_access)]

    stats = {
        "module": src.name, "sql_runs": sql_runs, "tables": len(nodes),
        "edges": len(edges), "unattributed": unattributed,
    }
    return {"nodes": nodes, "links": edges, "directed": True, "multigraph": True}, stats, table_ops, table_label


def run_one(src: Path, graph_path: Path, out_name: str):
    if not graph_path.exists():
        return None
    g, stats, tops, tlab = extract_module(src, graph_path)
    out = graph_path.parent / f"{out_name}.json"
    out.write_text(json.dumps(g, ensure_ascii=False), encoding="utf-8")
    print(f"  {stats['module']:<18} runs={stats['sql_runs']:<6} tables={stats['tables']:<5} "
          f"edges={stats['edges']:<6} unattr={stats['unattributed']}")
    return stats, tops, tlab


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", type=Path, help="single module dir")
    ap.add_argument("--root", type=Path, help="ARM root: process every module under it")
    ap.add_argument("--graph", type=Path, default=None, help="graph.json (default <src>/graphify-out/graph.json)")
    ap.add_argument("--out", default="graph_sql", help="output stem (default graph_sql)")
    ap.add_argument("--rollup", default=None, help="write corpus roll-up <name>.json/.md at root")
    args = ap.parse_args()

    targets: list[Path] = []
    if args.src:
        targets = [args.src]
    elif args.root:
        for gp in sorted(args.root.glob("*/graphify-out/graph.json")):
            targets.append(gp.parent.parent)
    else:
        print("error: pass --src or --root"); return 1

    all_stats = []
    corpus_access = Counter()
    corpus_ops = defaultdict(Counter)
    corpus_modules = defaultdict(set)
    corpus_label = {}
    for src in targets:
        gp = args.graph if (args.src and args.graph) else src / "graphify-out" / "graph.json"
        res = run_one(src, gp, args.out)
        if not res:
            continue
        stats, tops, tlab = res
        all_stats.append(stats)
        for k, c in tops.items():
            corpus_access[k] += c["read"] + c["write"]
            corpus_ops[k]["read"] += c["read"]; corpus_ops[k]["write"] += c["write"]
            corpus_modules[k].add(src.name)
            corpus_label.setdefault(k, tlab[k])

    tot = {"modules": len(all_stats),
           "sql_runs": sum(s["sql_runs"] for s in all_stats),
           "tables": len(corpus_access),
           "edges": sum(s["edges"] for s in all_stats)}
    print(f"\nTOTAL  modules={tot['modules']}  sql_runs={tot['sql_runs']}  "
          f"distinct_tables={tot['tables']}  edges={tot['edges']}")

    if args.rollup and args.root:
        j = {"totals": tot, "modules": all_stats,
             "tables": [{"table": corpus_label[k], "access": corpus_access[k],
                         "reads": corpus_ops[k]["read"], "writes": corpus_ops[k]["write"],
                         "modules": sorted(corpus_modules[k])}
                        for k, _ in corpus_access.most_common()]}
        (args.root / f"{args.rollup}.json").write_text(
            json.dumps(j, ensure_ascii=False, indent=1), encoding="utf-8")
        lines = ["# АРМ — карта данных (встроенный SQL → таблицы)", "",
                 f"Модулей: {tot['modules']} · SQL-запросов разобрано: {tot['sql_runs']} · "
                 f"таблиц: {tot['tables']} · рёбер метод→таблица: {tot['edges']}", "",
                 "## Топ-40 таблиц по обращениям", "",
                 "| Таблица | Обращений | Чтений | Записей | Модулей |",
                 "|---|---:|---:|---:|---|"]
        for k, c in corpus_access.most_common(40):
            lines.append(f"| {corpus_label[k]} | {c} | {corpus_ops[k]['read']} | "
                         f"{corpus_ops[k]['write']} | {len(corpus_modules[k])} |")
        (args.root / f"{args.rollup}.md").write_text("\n".join(lines), encoding="utf-8")
        print(f"rollup -> {args.rollup}.json / .md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
