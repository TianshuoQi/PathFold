#!/usr/bin/env python3
"""Turn enumeration output into a Chinese catalogue, compact JSON and HTML viewer."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import html
import json
from pathlib import Path
import re


LABELS = {
    "Compound": ("Compound", "c"), "Gene": ("Gene", "g"),
    "Disease": ("Disease", "d"), "Anatomy": ("Anatomy", "a"),
    "SideEffect": ("Side effect", "se"), "PharmacologicClass": ("Pharmacologic class", "pc"),
    "BiologicalProcess": ("Biological process", "bp"), "Pathway": ("Pathway", "pw"),
    "Symptom": ("Symptom", "s"), "CellularComponent": ("Cellular component", "cc"),
    "MolecularFunction": ("Molecular function", "mf"),
}
RELATIONS = {
    "BINDS": "binds", "INTERACTS": "interacts with", "ASSOCIATES": "associates with",
    "TREATS": "treats", "UPREGULATES": "upregulates", "DOWNREGULATES": "downregulates",
    "RESEMBLES": "resembles", "CAUSES": "causes", "EXPRESSES": "expresses",
    "LOCALIZES": "localizes to", "INCLUDES": "includes", "PALLIATES": "palliates",
    "PARTICIPATES": "participates in", "PRESENTS": "presents", "COVARIES": "covaries with",
    "REGULATES": "regulates",
}
EDGE = re.compile(
    r"\(`(?P<a>[^`]+)`[^)]*\)-\[`(?P<edge>[^`]+)`:(?P<types>[^]]+)\]"
    r"(?P<direction>->|-)\(`(?P<b>[^`]+)`[^)]*\)"
)


def display_pattern(candidate: dict) -> dict:
    """Read only the known emitted path syntax; keep exact Cypher as a fallback."""
    labels = {n["binding"]: n["labels"] for n in candidate["nodes"]}
    edges = [m.groupdict() for m in EDGE.finditer(candidate["source_query"])]
    adjacency = defaultdict(list)
    for i, e in enumerate(edges):
        adjacency[e["a"]].append((e["b"], i))
        adjacency[e["b"]].append((e["a"], i))
    ends = [n for n, neighbors in adjacency.items() if len(neighbors) == 1]
    simple = len(ends) == 2 and len(edges) + 1 == len(labels) and all(
        len(neighbors) <= 2 for neighbors in adjacency.values())
    order, ordered_edges = [], []
    if simple:
        # Prefer a Compound endpoint; preserve direction when traversing backwards.
        start = min(ends, key=lambda n: (labels[n] != ["Compound"], labels[n], n))
        previous, node = None, start
        while node is not None:
            order.append(node)
            next_edges = [(other, i) for other, i in adjacency[node] if other != previous]
            if not next_edges:
                break
            other, i = next_edges[0]
            ordered_edges.append((node, other, edges[i]))
            previous, node = node, other
        simple = len(order) == len(labels)
    if not simple:
        order, ordered_edges = list(labels), []
    totals = Counter(tuple(labels[n]) for n in order)
    seen = Counter()
    names, aliases = {}, {}
    for n in order:
        group = tuple(labels[n])
        seen[group] += 1
        label = ":".join(labels[n])
        chinese, alias = LABELS.get(label, (label, n))
        if totals[group] > 1:
            alias += str(seen[group])
        aliases[n] = alias
        names[n] = f"{chinese} {alias}"
    parts = [names[order[0]]] if simple else []
    diagram_edges = []
    for a, b, e in ordered_edges:
        types = e["types"].replace("`", "")
        direction = "undirected" if e["direction"] == "-" else ("rightward" if a == e["a"] else "leftward")
        left, right = ("←", "—") if direction == "leftward" else ("—", "→" if direction == "rightward" else "—")
        parts.extend([f"{left}{types}{right}", names[b]])
        diagram_edges.append({"type": types, "name": RELATIONS.get(types.split("_")[0], types), "direction": direction})
    source = candidate["source_query"]
    for old, new in aliases.items():
        source = source.replace(f"`{old}`", new)
    source = re.sub(r"\[`[^`]+`:([^]]+)\]", r"[:\1]", source)
    source = re.sub(r"`([A-Za-z_][A-Za-z0-9_]*)`", r"\1", source)
    source = source.replace(" AS value_0", " AS pathCount") if is_count(candidate) else source
    return {"names": names, "aliases": aliases, "path": " ".join(parts) if simple else "see source computation",
            "hops": len(edges) if simple else None, "source": source,
            "nodes": [{"name": names[n], "labels": ":".join(labels[n]), "is key": n in candidate["keys"]} for n in order] if simple else [],
            "edges": diagram_edges}


def is_count(candidate: dict) -> bool:
    return (len(candidate["columns"]) == 1 and candidate["columns"][0]["kind"] == "count_rows"
            and not candidate["columns"][0].get("distinct"))


def restore_text(use: dict, numbers: dict) -> str:
    codes = [numbers[i] for i in use["candidate_ids"]]
    rules = {r["rule"] for r in use["recoveries"]}
    if rules == {"R2a"} and len(codes) == 1:
        return "Join on the retained keys and the remaining matches, add the index count once per match, then sum; empty results become 0."
    if rules == {"R7"}:
        return "Join the index reads and the remaining matches on the retained shared keys, multiply the counts of the reads, then sum; empty results become 0."
    return "Keep the original filters and grouping; the recovery conditions are in the matching use record of the machine output."


def usage_example(use: dict, candidate: dict, pattern: dict, numbers: dict) -> dict:
    remaining = []
    for text in use["remaining_pattern"]:
        for binding, alias in use["aliases"].items():
            text = text.replace(f"`{binding}`", alias)
        text = re.sub(r"\[`[^`]+`(:[^]]+)\]", r"[\1]", text)
        remaining.append(text)
    keys = []
    for cid, read in zip(use["candidate_ids"], use["reads"]):
        if cid != candidate["id"]:
            continue
        mapping = {canonical: use["aliases"].get(original, original)
                   for original, canonical in read["bindings"].items()}
        keys.append({pattern["names"][key]: mapping[key] for key in candidate["keys"]})
    return {"joint reads": [numbers[i] for i in use["candidate_ids"]],
            "index keys to query variables": keys,
            "remaining matches": remaining, "recovery": restore_text(use, numbers),
            "original use record": use["id"]}


def readable_catalogue(result: dict) -> dict:
    candidates = sorted(result["candidates"], key=lambda c: c["id"])
    numbers = {c["id"]: f"C{i:03d}" for i, c in enumerate(candidates, 1)}
    uses = {u["id"]: u for u in result["uses"]}
    rows = []
    for c in candidates:
        pattern = display_pattern(c)
        keys = [pattern["names"][key] for key in c["keys"]]
        key_text = ", ".join(keys)
        count = is_count(c)
        per_query = defaultdict(list)
        for uid in c["usage_ids"]:
            use = uses[uid]
            for name in use["query_names"]:
                per_query[name].append(use)
        modes = []
        for name, options in sorted(per_query.items()):
            solo = [u for u in options if len(u["reads"]) == 1]
            example = min(solo or options, key=lambda u: (len(u["reads"]), u["id"]))
            modes.append({"query": name, "usage": "usable alone" if solo else "must be combined",
                          "example": usage_example(example, c, pattern, numbers)})
        placements = []
        for i in c["carrier_ids"]:
            kind = result["enumeration"]["carriers"][i]["kind"]
            if kind == "vertex":
                placements.append(f"vertex property on {key_text}")
            elif kind == "derived_edge":
                placements.append(f"derived edge property between {key_text}; the key order is fixed")
            else:
                placements.append(f"existing edge property, looked up by {key_text}")
        rows.append({"code": numbers[c["id"]],
                     "name": f"{pattern['hops'] or ''}-hop path " + ("count" if count else "result") + f" stored by {key_text}",
                     "computed path": pattern["path"], "hops": pattern["hops"],
                     "lookup keys": keys, "stored value": f"Number of matches of this path for fixed {key_text}." if count else "Property columns in the RETURN of the source computation.",
                     "value types": [column["type"] for column in c["columns"]],
                     "storage": placements, "queries": c["query_names"],
                     "history executions": c["history_execution_count"], "query usage": modes,
                     "source computation": pattern["source"], "original ID": c["id"],
                     "path diagram": {"nodes": pattern["nodes"], "relationships": pattern["edges"]}})
    return {"notes": ["Each item describes one candidate index; the stored values have not been computed.",
                     "History executions show how often the queries ran; they differ from the path match counts the index stores.",
                     "Usable alone means the query has a valid plan that reads only this candidate; the remaining matches, filters and aggregation still run.",
                     "Each query shows one checked usage plan; the full combinations are in the raw JSON, and the joint read list keeps repeated reads.",
                     "C codes are for reading the current candidate set; original IDs trace candidates across runs."],
            "summary": {"candidate count": len(rows), "query count": len(result["queries"]),
                     "single-key candidates": sum(len(r["lookup keys"]) == 1 for r in rows),
                     "two-key candidates": sum(len(r["lookup keys"]) == 2 for r in rows),
                     "candidates shared across queries": sum(len(r["queries"]) > 1 for r in rows)},
            "full statistics": candidate_statistics(result, rows), "candidates": rows}


def candidate_statistics(result: dict, rows: list[dict]) -> dict:
    """Count definitions, query coverage and usage witnesses as separate units."""
    by_id = {c["id"]: c for c in result["candidates"]}
    readable = {r["original ID"]: r for r in rows}
    sources, key_groups = defaultdict(list), defaultdict(list)
    for c in result["candidates"]:
        prefix = c["source_query"].rsplit("\nRETURN ", 1)[0]
        sources[prefix].append(c["id"])
        # Preserve exact source clauses, column definitions and typed bindings.
        # Only the order of the output keys is ignored for this grouping.
        signature = {"kind": c["kind"], "nodes": c["nodes"], "source": prefix,
                     "keys": sorted(c["keys"]), "columns": c["columns"],
                     "predicates": c["predicates"]}
        key_groups[json.dumps(signature, sort_keys=True)].append(c["id"])
    matrix = []
    for hops in sorted({r["hops"] for r in rows}, key=lambda n: -1 if n is None else n):
        selected = [r for r in rows if r["hops"] == hops]
        matrix.append({"hops": hops, "single key": sum(len(r["lookup keys"]) == 1 for r in selected),
                       "two keys": sum(len(r["lookup keys"]) == 2 for r in selected), "total": len(selected),
                       "share": round(100 * len(selected) / len(rows), 2) if rows else 0})
    sharing = Counter(len(c.get("query_ids", c["query_names"])) for c in result["candidates"])
    schemes = Counter(len(u["reads"]) for u in result["uses"])
    solo = {(u.get("query_id"), cid) for u in result["uses"] if len(u["reads"]) == 1 for cid in u["candidate_ids"]}
    query_stats = []
    for index, q in enumerate(result["queries"]):
        qid = q.get("id", str(index))
        cs = [c for c in result["candidates"] if qid in c.get("query_ids", [])]
        uses = [u for u in result["uses"] if u.get("query_id") == qid]
        coverage = [c for c in result.get("coverage", []) if c["query"] == qid]
        query_stats.append({"query": ", ".join(q.get("names", [qid])), "queryID": qid,
                            "history executions": sum(e["count"] for e in q.get("executions", [])),
                            "candidate count": len(cs), "single key": sum(len(c["keys"]) == 1 for c in cs),
                            "two keys": sum(len(c["keys"]) == 2 for c in cs),
                            "shared candidates": sum(len(c.get("query_ids", c["query_names"])) > 1 for c in cs),
                            "candidates usable alone": sum((qid, c["id"]) in solo for c in cs),
                            "one-read plans": sum(len(u["reads"]) == 1 for u in uses),
                            "two-read plans": sum(len(u["reads"]) == 2 for u in uses),
                            "coverage status": sorted({c["status"] for c in coverage}),
                            "search truncated": any(c.get("truncated", False) for c in coverage)})
    query_stats.sort(key=lambda q: q["query"])
    source_stats = []
    for prefix, ids in sources.items():
        first = readable[ids[0]]
        source_stats.append({"computed path": first["computed path"], "hops": first["hops"],
                             "single key": sum(len(by_id[i]["keys"]) == 1 for i in ids),
                             "two keys": sum(len(by_id[i]["keys"]) == 2 for i in ids),
                             "candidate count": len(ids), "covered queries": len({q for i in ids for q in by_id[i].get("query_ids", by_id[i]["query_names"])}),
                             "candidate codes": sorted(readable[i]["code"] for i in ids), "source pattern": prefix})
    source_stats.sort(key=lambda r: (r["hops"] or 0, r["computed path"], r["source pattern"]))
    for i, source in enumerate(source_stats, 1):
        source["source path group"] = f"P{i:03d}"
    groups = []
    for ids in key_groups.values():
        names = sorted(readable[i]["code"] for i in ids)
        first = readable[ids[0]]
        groups.append({"candidate codes": names, "computed path": first["computed path"],
                       "key orders": [readable[i]["lookup keys"] for i in sorted(ids)],
                       "covered queries": len({q for i in ids for q in by_id[i].get("query_ids", by_id[i]["query_names"])}),
                       "covered query names": sorted({q for i in ids for q in by_id[i]["query_names"]})})
    groups.sort(key=lambda g: g["candidate codes"])
    reverse_pairs = [g for g in groups if len(g["key orders"]) == 2 and len(g["key orders"][0]) == 2
                     and g["key orders"][0] == list(reversed(g["key orders"][1]))]
    types = Counter(c["kind"] for c in result["candidates"])
    columns = Counter(column["kind"] for c in result["candidates"] for column in c["columns"])
    all_uses = {(u.get("query_id"), cid) for u in result["uses"] for cid in u["candidate_ids"]}
    total = len(rows)
    coverage_counts = Counter(c["status"] for c in result.get("coverage", []))
    return {
        "methodology": ["Candidate definitions are counted by original ID; a candidate used by several queries counts once globally.",
                     "Per-query statistics count shared candidates repeatedly, so the sum of per-query candidate counts is not the global count.",
                     "Usage plans are counted by complete output record, including binding maps and alternative positions; plans are not indexes.",
                     "Source path groups merge by the canonical source text before RETURN and keep MATCH clause boundaries.",
                     "Key-order groups only ignore the output key order and keep the source pattern, key set, computed columns and filters; they are for presentation and do not merge physical indexes.",
                     "Nothing is materialized or measured; performance cannot be inferred from candidate counts or sharing."],
        "overview": {"total candidates": total, "total queries": len(result["queries"]),
                 "queries with candidates": sum(q["candidate count"] > 0 for q in query_stats),
                 "history executions": result.get("history", {}).get("execution_count"),
                 "single-key candidates": sum(len(r["lookup keys"]) == 1 for r in rows),
                 "two-key candidates": sum(len(r["lookup keys"]) == 2 for r in rows),
                 "COUNT(*) candidates": sum(is_count(c) for c in result["candidates"]),
                 "single-query candidates": sharing.get(1, 0),
                 "candidates shared across queries": sum(n for q,n in sharing.items() if q > 1),
                 "candidate-query links": sum(q["candidate count"] for q in query_stats),
                 "sum of candidate link frequencies": sum(c["history_execution_count"] for c in result["candidates"]),
                 "total usage plans": len(result["uses"]), "canonical source path groups": len(source_stats),
                 "combination-only candidate-query links": len(all_uses - solo),
                 "min candidates per query": min((q["candidate count"] for q in query_stats), default=0),
                 "max candidates per query": max((q["candidate count"] for q in query_stats), default=0)},
        "path length and keys": matrix,
        "query reuse distribution": [{"covered queries": n, "candidate count": count} for n,count in sorted(sharing.items())],
        "per-query coverage": query_stats,
        "usage plans": [{"reads": n, "plans": count} for n,count in sorted(schemes.items())],
        "key order analysis": {"groups ignoring key order": len(groups), "key-order-only pairs": len(reverse_pairs),
                    "candidates involved": sum(len(g["candidate codes"]) for g in reverse_pairs),
                    "entries saved by grouping": total - len(groups), "pairs": reverse_pairs},
        "most shared computations": sorted(groups, key=lambda g: (-g["covered queries"], g["candidate codes"]))[:10],
        "all source path groups": source_stats,
        "candidate types": dict(types), "column types": dict(columns),
        "enumeration checks": {"generation attempts": sum(c.get("generated", 0) for c in result.get("coverage", [])),
                     "combination checks": sum(c.get("combinations", 0) for c in result.get("coverage", [])),
                     "engine candidates": result.get("enumeration", {}).get("engine_candidate_count"),
                     "final candidates": total, "coverage status": dict(coverage_counts),
                     "truncated query parts": sum(c.get("truncated", False) for c in result.get("coverage", []))}}


def stats_table(headers: list[str], records: list[dict]) -> list[str]:
    return ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)] + [
        "| " + " | ".join(cell(r.get(h, "")) for h in headers) + " |" for r in records]


def statistics_markdown(stats: dict) -> str:
    t, k, e = stats["overview"], stats["key order analysis"], stats["enumeration checks"]
    lines = ["# Hetionet: statistics of all candidates", "",
             f"**{t['total candidates']} candidates** cover **{t['queries with candidates']}/{t['total queries']} queries**. {t['COUNT(*) candidates']} store COUNT(*) path match counts; {t['single-key candidates']} have a single key and {t['two-key candidates']} have two keys.", "",
             "## Path length and storage keys", ""]
    lines += stats_table(["hops", "single key", "two keys", "total", "share"], stats["path length and keys"])
    lines += ["", "Shares are in %. The cells of this table are disjoint and add up to the global candidate count.", "",
              "## Query coverage and sharing", "",
              f"{t['single-query candidates']} candidates serve one history query and {t['candidates shared across queries']} are shared across queries. All candidates form {t['candidate-query links']} candidate-query links.", ""]
    lines += stats_table(["covered queries", "candidate count"], stats["query reuse distribution"])
    lines += ["", f"Each query gets {t['min candidates per query']}-{t['max candidates per query']} candidates. The table below is per query; shared candidates appear in several rows, so the column sum {t['candidate-query links']} is not the global candidate count.", ""]
    lines += stats_table(["query", "candidate count", "single key", "two keys", "shared candidates", "one-read plans", "two-read plans"], stats["per-query coverage"])
    lines += ["", "## Key-order variants among the candidates", "",
              f"**{k['key-order-only pairs']} pairs ({k['candidates involved']} candidates)** have the same source pattern, key set, filters and computed columns and differ only in the order of their two keys. Ignoring that order, the {t['total candidates']} definitions can be shown as **{k['groups ignoring key order']} groups**.", "",
              "No candidate is removed and this is not a proven minimal index set: the key order determines the derived edge direction and the read interface, which a physical merge still has to handle. The full pairs are in the statistics JSON.", "",
              "## Usage plans", ""]
    lines += stats_table(["reads", "plans"], stats["usage plans"])
    lines += ["", f"{t['total usage plans']} usage records in total, including uses of the same candidate at different path positions or with different binding maps. {t['combination-only candidate-query links']} candidate-query links have only combined uses and no single-read use.", "",
              f"The history has {t['history executions']} benchmark executions; adding up the link frequencies of the candidates gives {t['sum of candidate link frequencies']}, which counts a query once per alternative candidate and is not the number of workload executions.", "",
              "## Most shared computations", "", "Definitions that differ only in key order are shown together; covered queries is the union over the group.", ""]
    top = [{"candidates": ", ".join(g["candidate codes"]), "computed path": g["computed path"],
            "lookup keys": " / ".join(", ".join(keys) for keys in g["key orders"]), "covered queries": g["covered queries"]}
           for g in stats["most shared computations"]]
    lines += stats_table(["candidates", "computed path", "lookup keys", "covered queries"], top)
    lines += ["", "## Statistics of all source paths", "",
              f"Merging by canonical source text gives {t['canonical source path groups']} source path groups, keeping MATCH clause boundaries. Each candidate belongs to exactly one group, so the candidate counts add up to {t['total candidates']}. Candidates in one group differ mainly in their storage keys.", ""]
    source_rows = [{**g, "candidate codes": ", ".join(g["candidate codes"])} for g in stats["all source path groups"]]
    lines += stats_table(["source path group", "computed path", "hops", "single key", "two keys", "candidate count", "covered queries", "candidate codes"], source_rows)
    lines += ["", "## Enumeration and methodology", "",
              f"This run made {e['generation attempts']} generation attempts and {e['combination checks']} combination checks. The engine exported {e['engine candidates']} distinct definitions, and {e['final candidates']} remain after applying the proper-subpath scope; {e['truncated query parts']} query parts hit the search limit.", ""]
    lines += ["- " + text for text in stats["methodology"]]
    return "\n".join(lines) + "\n"


def statistics_html(stats: dict) -> str:
    def table(headers, records):
        return '<table><tr>' + ''.join(f'<th>{html.escape(h)}</th>' for h in headers) + '</tr>' + ''.join(
            '<tr>' + ''.join(f'<td>{html.escape(str(r.get(h,"")))}</td>' for h in headers) + '</tr>' for r in records) + '</table>'
    t, k = stats["overview"], stats["key order analysis"]
    return f'''<section class="card" id="statistics"><h2>Statistics of all candidates</h2>
<p>Covers {t['queries with candidates']}/{t['total queries']} queries; {t['COUNT(*) candidates']} candidates store COUNT(*) path match counts. The statistics below cover the whole candidate set.</p>
{table(['hops','single key','two keys','total','share'],stats['path length and keys'])}
<p class="muted">Shares are in %. {t['single-query candidates']} candidates serve one query and {t['candidates shared across queries']} are shared across queries.</p>
<p><strong>{k['key-order-only pairs']} candidate pairs differ only in the order of their two keys</strong>, involving {k['candidates involved']} definitions; ignoring that order they form {k['groups ignoring key order']} groups. Physical indexes still distinguish the key order and the derived edge direction; no candidate is removed here.</p>
<details><summary>Coverage of every query</summary><p class="muted">Shared candidates appear in several rows; the per-query sum {t['candidate-query links']} is not the global candidate count.</p>
{table(['query','candidate count','single key','two keys','shared candidates'],stats['per-query coverage'])}</details>
<details><summary>Reuse distribution and usage plans</summary>
{table(['covered queries','candidate count'],stats['query reuse distribution'])}{table(['reads','plans'],stats['usage plans'])}
<p class="muted">{t['total usage plans']} usage records; {t['combination-only candidate-query links']} candidate-query links have only combined uses. Plans include alternative positions and variable maps; they are not indexes.</p></details></section>'''


def cell(value) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def markdown(catalogue: dict, summary_name: str = "candidates.summary.md") -> str:
    rows = catalogue["candidates"]
    stats = catalogue["full statistics"]
    total, keys = stats["overview"], stats["key order analysis"]
    lines = ["# Hetionet candidate indexes: explanation", "", "## Overview of all candidates", "",
             f"{total['total candidates']} candidates cover {total['queries with candidates']}/{total['total queries']} queries; {total['COUNT(*) candidates']} store COUNT(*) path match counts.", ""]
    lines += stats_table(["hops", "single key", "two keys", "total", "share"], stats["path length and keys"])
    lines += ["", f"Shares are in %. {total['candidates shared across queries']} candidates are shared across queries; {total['single-query candidates']} serve one query. {keys['key-order-only pairs']} candidate pairs differ only in the order of their two keys; ignoring that order they form {keys['groups ignoring key order']} groups, and the candidates themselves are unchanged.", "",
              f"See [full statistics]({summary_name}) for details; the CSV files of all candidates and of per-query coverage allow further analysis.", "",
              "Each item below explains the computed path, lookup keys, stored value and query usage of one candidate definition. Nothing is materialized yet.", "",
              "## Three examples", "", "| Code | Computed path | Lookup keys | Stored value |", "|---|---|---|---|",]
    examples = [r for code in ("C225", "C081", "C193") for r in rows if r["code"] == code]
    # These labels are links only: descriptions always come from this run's data.
    for r in examples or rows[:3]:
        lines.append(f"| [{r['code']}](#{r['code'].lower()}) | {cell(r['computed path'])} | {cell(', '.join(r['lookup keys']))} | {cell(r['stored value'])} |")
    lines += ["", "History executions count how often the queries that use a candidate ran; they are not index content.", "",
              "## By query", "", "| History query | Candidates |", "|---|---|"]
    per_query = defaultdict(list)
    for r in rows:
        for q in r["queries"]:
            per_query[q].append(r["code"])
    for query, codes in sorted(per_query.items()):
        lines.append(f"| {query} | " + ", ".join(f"[{c}](#{c.lower()})" for c in codes) + " |")
    for r in rows:
        lines += ["", f"## {r['code']}", "", r["name"] + ".", "",
                  f"- **Computed path**: {r['computed path']}", f"- **Lookup keys**: {', '.join(r['lookup keys'])}",
                  f"- **Stored value**: {r['stored value']} Type: {', '.join(r['value types'])}.",
                  f"- **Storage**: {'; '.join(r['storage'])}.",
                  f"- **History executions**: {r['history executions']}.", "",
                  "| Query | Usage | Candidates read in the example |", "|---|---|---|"]
        for mode in r["query usage"]:
            codes = " + ".join(mode["example"]["joint reads"])
            lines.append(f"| {mode['query']} | {mode['usage']} | {codes} |")
        if r["query usage"]:
            mode = r["query usage"][0]
            example = mode["example"]
            remaining = "; ".join(example["remaining matches"]) or "no remaining original relationships; join index records on the retained keys"
            lines += ["", f"Example: `{mode['query']}`", "",
                      f"- Index keys to query variables: {json.dumps(example['index keys to query variables'],ensure_ascii=False)}",
                      f"- Retained matches: {remaining}.", f"- Recovery: {example['recovery']}"]
        lines += ["", "Source computation (variable names simplified, MATCH boundaries kept):", "", "```cypher", r["source computation"], "```", "",
                  f"Trace ID: `{r['original ID']}`."]
    return "\n".join(lines) + "\n"


PAGE = r'''<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Hetionet candidate indexes</title><style>
:root{color-scheme:light;font-family:system-ui,"Noto Sans CJK SC",sans-serif;color:#1c3040;background:#f3f6fa}*{box-sizing:border-box}body{margin:0}header,main{max-width:1180px;margin:auto;padding:24px}header{padding-bottom:12px}h1{font-size:28px;margin:8px 0}p{line-height:1.7}.muted{color:#526678;font-size:14px}.bar{display:flex;gap:12px;flex-wrap:wrap;position:sticky;top:0;background:#f3f6fa;padding:14px 0;z-index:2}input,select{padding:10px;border:1px solid #b8c6d3;border-radius:6px;background:white;font:inherit}input{flex:1;min-width:200px}#results{display:grid;gap:18px}.card{background:white;border:1px solid #d6e0e9;border-radius:12px;padding:22px}.card h2{font-size:19px;margin:0 0 16px}.code{color:#174a80;display:inline-block;min-width:58px}.path{display:flex;align-items:center;overflow-x:auto;padding:12px 0 18px;gap:6px}.node{text-align:center;border:1px solid #a8b9c7;border-radius:9px;padding:10px 12px;white-space:nowrap;background:#f4f7fa}.node.key{border:2px solid #257353;background:#eaf7f0}.node small{display:block;font-size:11px;color:#526678;margin-top:4px}.edge{text-align:center;min-width:100px;font-size:12px;color:#526678}.edge small{display:block;font-size:10px}.edge b{display:block;letter-spacing:2px;color:#7c93a7;font-size:19px}.tag{display:inline-block;padding:3px 8px;border-radius:5px;background:#eff4fa;margin:2px;font-size:13px}dl{display:grid;grid-template-columns:110px 1fr;gap:12px;margin:8px 0 16px}dt{color:#526678}dd{margin:0;line-height:1.6}details{border-top:1px solid #e0e7ee;padding-top:13px;margin-top:13px}summary{cursor:pointer;color:#174a80;font-weight:600}pre{background:#f4f6f9;padding:14px;border-radius:6px;white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px;line-height:1.65}table{border-collapse:collapse;width:100%;margin:14px 0;font-size:14px}th,td{text-align:left;border-bottom:1px solid #e0e7ee;padding:9px}a{color:#174a80}.hidden{display:none!important}.intro{padding:12px 16px;background:#eaf1fa;border-radius:8px}#empty{padding:30px}button{font:inherit;padding:8px 12px;border:1px solid #b8c6d3;background:white;border-radius:6px;cursor:pointer}.example{border-left:3px solid #b0c5d7;padding-left:14px;margin:16px 0}.facts{display:flex;gap:10px;flex-wrap:wrap}.fact{background:white;padding:10px 14px;border-radius:8px}.fact strong{font-size:22px;margin-right:5px}@media(max-width:600px){header,main{padding:16px}.card{padding:15px}dl{grid-template-columns:82px 1fr}.bar{position:static}h1{font-size:24px}}[id]{scroll-margin-top:80px}
</style><header><p class="muted">Query history → candidate index set</p><h1>What does each candidate index store?</h1>
<p>Each card describes a path, its lookup keys and the stored statistic. Green vertices are lookup keys. Candidates are not materialized.</p><div class="facts">__FACTS__</div>
<p class="intro">__EXAMPLES__The same path aggregated by different vertices or vertex pairs gives different candidates. History executions show query frequency, not the path counts an index stores.</p></header>
<main>__OVERVIEW__<div class="bar"><input id="search" aria-label="Search candidates" placeholder="Search code, query, vertex type or relationship, e.g. C225 / 3-03 / BINDS">
<select id="query" aria-label="Filter by query"><option value="">All queries</option>__QUERIES__</select>
<select id="keys" aria-label="Filter by keys"><option value="">All lookup keys</option><option value="1">Single key</option><option value="2">Two keys</option></select>
<select id="hops" aria-label="Filter by hops"><option value="">All hops</option><option value="1">1 hop</option><option value="2">2 hops</option><option value="3">3 hops</option></select><button id="reset">Clear filters</button></div>
<p id="counter" class="muted" aria-live="polite"></p><div id="results">__CARDS__</div><p id="empty" class="hidden">No matching candidates.</p>
<p class="muted">Each query shows one checked plan. The full combinations and internal check records are in the adjacent machine JSON. Codes apply to this candidate set only; trace IDs are in the card details.__NOTICE__</p></main>
<script>
const cards=[...document.querySelectorAll('.card')];
const controls=['search','query','keys','hops'].map(id=>document.getElementById(id));
function filter(){const [text,q,k,h]=controls.map(x=>x.value);let n=0;
for(const card of cards){const show=card.dataset.search.includes(text.trim().toLowerCase())&&(!q||JSON.parse(card.dataset.queries).includes(q))&&(!k||card.dataset.keys===k)&&(!h||card.dataset.hops===h);card.classList.toggle('hidden',!show);if(show)n++;}
document.getElementById('counter').textContent=`Showing ${n} / ${cards.length} candidates`;
document.getElementById('empty').classList.toggle('hidden',n!==0);}
controls.forEach(x=>x.addEventListener('input',filter));
document.getElementById('reset').addEventListener('click',()=>{controls.forEach(x=>x.value='');filter();});
function showHash(){const id=location.hash.slice(1);const target=document.getElementById(id);if(target&&target.classList.contains('card')){controls.forEach(x=>x.value='');controls[0].value=id;filter();target.scrollIntoView();}}
window.addEventListener('hashchange',showHash);filter();showHash();
</script></html>'''


def html_page(catalogue: dict) -> str:
    esc = lambda value: html.escape(str(value), quote=True)
    cards = []
    all_queries = set()
    for r in catalogue["candidates"]:
        all_queries.update(r["queries"])
        diagram = []
        for i, node in enumerate(r["path diagram"]["nodes"]):
            if i:
                edge = r["path diagram"]["relationships"][i - 1]
                arrow = {"undirected": "────", "rightward": "───→", "leftward": "←───"}[edge["direction"]]
                diagram.append(f'<div class="edge">{esc(edge["name"])}<small>{esc(edge["type"])}</small><b>{arrow}</b></div>')
            css = "node key" if node["is key"] else "node"
            diagram.append(f'<div class="{css}">{esc(node["name"])}<small>{esc(node["labels"])}{" · lookup key" if node["is key"] else ""}</small></div>')
        examples = []
        for mode in r["query usage"]:
            example = mode["example"]
            codes = " + ".join(f'<a href="#{esc(code)}">{esc(code)}</a>' for code in example["joint reads"])
            mappings = "; ".join(", ".join(f"{k} maps to {v}" for k,v in read.items()) for read in example["index keys to query variables"])
            remaining = "\n".join(example["remaining matches"]) or "no remaining original relationships; join index records on the retained keys"
            examples.append(f'<div class="example"><strong>{esc(mode["query"])} · {esc(mode["usage"])}</strong><p>Reads {codes}. {esc(mappings)}.</p><p class="muted">Retained matches:</p><pre>{esc(remaining)}</pre><p>{esc(example["recovery"])}</p></div>')
        modes = "".join(f'<tr><td>{esc(m["query"])}</td><td>{esc(m["usage"])}</td></tr>' for m in r["query usage"])
        search = serialized_for_search(r)
        cards.append(f'''<article class="card" id="{r['code']}" data-search="{esc(search)}" data-queries="{esc(json.dumps(r['queries']))}" data-keys="{len(r['lookup keys'])}" data-hops="{r['hops'] or ''}">
<h2><span class="code">{r['code']}</span> {esc(r['name'])}</h2><div class="path" aria-label="{esc(r['computed path'])}">{''.join(diagram)}</div>
<dl><dt>Looked up by</dt><dd>{esc(', '.join(r['lookup keys']))}</dd><dt>Stores</dt><dd>{esc(r['stored value'])} <span class="tag">{esc(' / '.join(r['value types']))}</span></dd><dt>Stored in</dt><dd>{esc('; '.join(r['storage']))}</dd><dt>Used by</dt><dd>{''.join('<span class="tag">'+esc(q)+'</span>' for q in r['queries'])}</dd><dt>History frequency</dt><dd>{r['history executions']} query executions</dd></dl>
<details><summary>How queries use this index</summary><table><tr><th>Query</th><th>Needs other candidates</th></tr>{modes}</table>{''.join(examples)}</details>
<details><summary>Cypher source computation and trace ID</summary><p class="muted">Variable names are simplified; the original MATCH boundaries are kept. Relationship-uniqueness within one MATCH can differ from separate clauses.</p><pre>{esc(r['source computation'])}</pre><p class="muted">{esc(r['original ID'])}</p></details></article>''')
    facts = "".join(f'<div class="fact"><strong>{count}</strong>{esc(name)}</div>' for name,count in catalogue["summary"].items())
    options = "".join(f'<option value="{esc(q)}">{esc(q)}</option>' for q in sorted(all_queries))
    codes = {r["code"] for r in catalogue["candidates"]}
    examples = [c for c in ("C225", "C081", "C193") if c in codes] or sorted(codes)[:3]
    links = "Start with " + ", ".join(f'<a href="#{c}">{c}</a>' for c in examples) + ". " if examples else ""
    return PAGE.replace("__FACTS__",facts).replace("__QUERIES__",options).replace("__CARDS__","\n".join(cards)).replace("__EXAMPLES__",links).replace("__OVERVIEW__",statistics_html(catalogue["full statistics"])).replace("__NOTICE__","")


def serialized_for_search(row: dict) -> str:
    return " ".join([row["code"], row["name"], row["computed path"], *row["queries"], row["original ID"]]).lower()


def write_reports(result: dict, output: Path) -> dict:
    catalogue = readable_catalogue(result)
    paths = {"json": output.with_name(output.stem + ".readable.json"),
             "markdown": output.with_suffix(".md"), "html": output.with_suffix(".html"),
             "statistics_json": output.with_name(output.stem + ".summary.json"),
             "statistics_markdown": output.with_name(output.stem + ".summary.md"),
             "candidates_csv": output.with_suffix(".csv"),
             "queries_csv": output.with_name(output.stem + ".queries.csv")}
    if output.resolve() in {p.resolve() for p in paths.values()}:
        raise ValueError("Readable reports must not overwrite the machine output")
    paths["json"].write_text(json.dumps(catalogue,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    paths["markdown"].write_text(markdown(catalogue,paths["statistics_markdown"].name),encoding="utf-8")
    paths["html"].write_text(html_page(catalogue),encoding="utf-8")
    paths["statistics_json"].write_text(json.dumps(catalogue["full statistics"],ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    paths["statistics_markdown"].write_text(statistics_markdown(catalogue["full statistics"]),encoding="utf-8")
    fields = ["code", "name", "computed path", "hops", "lookup keys", "stored value", "storage", "covered queries", "queries", "history executions", "original ID"]
    with paths["candidates_csv"].open("w",encoding="utf-8-sig",newline="") as handle:
        writer = csv.DictWriter(handle,fieldnames=fields)
        writer.writeheader()
        for row in catalogue["candidates"]:
            data = {key: row.get(key, "") for key in fields}
            data["covered queries"] = len(row["queries"])
            writer.writerow({key: "; ".join(value) if isinstance(value,list) else value for key,value in data.items()})
    fields = ["query", "history executions", "candidate count", "single key", "two keys", "shared candidates", "candidates usable alone", "one-read plans", "two-read plans", "search truncated"]
    with paths["queries_csv"].open("w",encoding="utf-8-sig",newline="") as handle:
        writer = csv.DictWriter(handle,fieldnames=fields,extrasaction="ignore")
        writer.writeheader()
        writer.writerows(catalogue["full statistics"]["per-query coverage"])
    return paths


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="enumeration candidates.json")
    args = parser.parse_args()
    result = json.loads(args.input.read_text(encoding="utf-8"))
    for kind,path in write_reports(result,args.input).items():
        print(f"{kind}: {path}")


if __name__ == "__main__":
    main()
