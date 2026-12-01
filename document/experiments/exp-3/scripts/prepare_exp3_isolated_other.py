#!/usr/bin/env python3
"""Write one LSQB, FinBench, or Hetionet Exp3 query's index setup SQL.

The caller runs this SQL on a fresh copy of the workload's pristine baseline.
The copy can be removed after timing the query, so each case sees only its own
index definition.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

from prepare_exp3_tpch import index_sql


ROOT = Path(__file__).resolve().parents[3]
WORKLOADS = {"lsqb", "finbench", "hetionet"}


def setup_for(case: dict) -> Path:
    workload = case["workload"]
    if workload not in WORKLOADS:
        raise ValueError(f"unsupported workload: {workload}")
    query = case["query"]
    directory = query.replace("-", "") if workload == "finbench" else query
    canonical = ROOT / "NeuG/queries/index" / workload / directory / "index.cypher"
    recorded = case.get("index_setup")
    if recorded != str(canonical.relative_to(ROOT)):
        raise ValueError(f"index setup differs from canonical source for {case['id']}: {recorded}")
    if not canonical.is_file():
        raise ValueError(f"missing index setup: {canonical}")
    return canonical


def sql_for(manifest: Path, case_id: str) -> str:
    cases = json.loads(manifest.read_text())["cases"]
    matches = [case for case in cases if case["id"] == case_id]
    if len(matches) != 1:
        raise ValueError(f"expected one manifest case for {case_id}, found {len(matches)}")
    case = matches[0]
    source = setup_for(case)
    raw = source.read_text()
    targets = set()
    for table, properties in re.findall(r"(?i)\bFILL\s+(\w+)\s*\(([^)]*)\)", raw):
        columns = [part.strip() for part in properties.split(",") if part.strip()]
        targets.add(f"fill_{table}_{'_'.join(columns)}")
    if not targets or not case.get("expected_indexes"):
        raise ValueError(f"index setup has no expected FILL index: {case_id}")
    if {target.rstrip("_") for target in targets} != {
            target.rstrip("_") for target in case["expected_indexes"]}:
        raise ValueError(f"FILL targets and manifest differ: {case_id}")
    return index_sql(raw, case_id)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case-id", required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out-sql", type=Path, required=True)
    args = parser.parse_args()
    sql = sql_for(args.manifest.resolve(), args.case_id)
    args.out_sql.parent.mkdir(parents=True, exist_ok=True)
    args.out_sql.write_text(sql)


if __name__ == "__main__":
    main()
