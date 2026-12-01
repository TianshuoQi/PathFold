#!/usr/bin/env python3
"""Render the FILL setup needed by one Exp3 BI SF1 query.

The caller applies this SQL to a fresh copy of the BI baseline database and
discards that copy after measuring the query. A query may require several FILL
definitions; no setup from another BI query is included.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "NeuG/scripts/benchmark"))

import render_bi_node_indexes as node_indexes
import run_workload as rw
from make_exp3_sf1_manifest import render_dollars
from prepare_exp3_bi_sf1 import setup_sql as original_setup

INDEX = ROOT / "NeuG/queries/index/ldbc-bi"
CANONICAL = {
    "bi4": "bi9",  # BI4's Exp3 query uses ROOT_POST, not BI4_MESSAGE_COUNT.
    "bi9": "bi9",
    "bi10": "bi10",
}


def setup_sql(case: dict) -> str:
    """Return complete SQL for the case's isolated index group."""
    if case.get("workload") != "bi":
        raise ValueError("expected a BI case")
    name = case["query"]
    if case["id"] != "bi-" + name:
        raise ValueError("BI case ID and query disagree")
    if name in {"bi2", "bi3", "bi5", "bi8", "bi11", "bi12", "bi13", "bi14a", "bi16", "bi17"}:
        sql, _ = original_setup(rw, node_indexes, render_dollars, name)
    elif name in CANONICAL:
        sql = (INDEX / CANONICAL[name] / "index.cypher").read_text()
    elif name == "bi6":
        sql = (INDEX / "bi6/index.cypher").read_text()
    elif name == "bi15":
        workload = rw.workload_for_query_set(rw.WORKLOADS["bi-sf1"], "baseline")
        rows = rw.load_experiment_rows(ROOT / "parameters/bi-sf1/experiment-benchmark.csv")
        matched = rw.experiment_rows_for_query(workload, "bi-15.cypher", rows)
        selected = next((row for row in matched if row["sample_index"] == 1), None)
        if selected is None:
            raise ValueError("missing BI15 SF1 sample 1")
        params = rw.parse_experiment_params(workload, "bi-15.cypher", selected)[0]
        sql = node_indexes.render("bi15", params)["setup"]
    elif name == "bi19":
        # BI19 uses the canonical BI14 reply counts in both directions. Its
        # online query has no private BI19 weight FILL.
        statements = rw.split_cypher_statements((INDEX / "bi14/index.cypher").read_text())
        wanted = {"bi14_case1_fwd", "bi14_case1_rev"}
        sql = "\n".join(statement.rstrip() + ";" for statement in statements
                        if any(re.search(r"\b" + column + r"\b", statement, re.I)
                               for column in wanted))
    elif name == "bi20":
        statements = rw.split_cypher_statements((INDEX / "bi20/index.cypher").read_text())
        wanted = {"bi20StudyPairCount", "bi20MinYearGap"}
        sql = "\n".join(statement.rstrip() + ";" for statement in statements
                        if any(re.search(r"\b" + column + r"\b", statement, re.I)
                               for column in wanted))
    else:
        raise ValueError(f"unsupported BI query: {name}")
    if re.search(r"\{\}|\$[A-Za-z_]\w*", sql):
        raise ValueError(f"unrendered BI index parameter: {name}")
    actual = {"fill_" + table + "_" + prop.strip()
              for table, properties in re.findall(r"(?i)\bFILL\s+(?:/\*.*?\*/\s*)?(\w+)\s*\(([^)]*)\)", sql, re.S)
              for prop in (properties.split(",") if properties.strip() else [""])}
    if "fill_ROOT_POST_" in actual:
        actual.add("fill_ROOT_POST_variableLength")
    missing = [target for target in case["expected_indexes"]
               if not any(a.casefold().startswith(target.casefold()) for a in actual)]
    if missing:
        raise ValueError(f"setup misses expected FILL targets for {name}: {missing}")
    return sql.rstrip() + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case-id", required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out-sql", type=Path, required=True)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    matches = [case for case in manifest["cases"] if case["id"] == args.case_id]
    if len(matches) != 1:
        raise ValueError(f"expected exactly one case {args.case_id}")
    sql = setup_sql(matches[0])
    args.out_sql.parent.mkdir(parents=True, exist_ok=True)
    args.out_sql.write_text(sql)
    print(f"{args.case_id}: {len(rw.split_cypher_statements(sql))} setup statements")


if __name__ == "__main__":
    main()
