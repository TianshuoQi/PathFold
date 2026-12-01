#!/usr/bin/env python3
"""Extend the frozen 64-case SF1 manifest with seven BI queries, one parameter each."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "NeuG/scripts/benchmark"))
import run_workload as rw
import render_bi_node_indexes as bi

EXPECTED = {
    "bi4": ["fill_ROOT_POST_variableLength"],
    "bi6": ["fill_PERSON_likeCount"],
    "bi9": ["fill_ROOT_POST_variableLength"],
    "bi10": ["fill_PERSON_countryName"],
    "bi15": ["fill_KNOWS_windowInteractionSum"],
    "bi19": ["fill_KNOWS_bi14_case1_fwd"],
    "bi20": ["fill_KNOWS_bi20StudyPairCount"],
}
BI20_NONEMPTY = {"company": "DHL_Aero_Expreso", "person2Id": 32985348838678}


def fill(template: str, values: list[object]) -> str:
    iterator = iter(values)
    sql = re.sub(r"\{\}", lambda _match: str(next(iterator)), template)
    if "{}" in sql:
        raise ValueError("unrendered BI placeholder")
    return sql


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists() or args.out.parent.exists():
        raise ValueError("use a new manifest directory")
    base = json.loads(args.base_manifest.read_text())
    cases = base["cases"]
    if len(cases) != 64 or sum(c["workload"] == "bi" for c in cases) != 10:
        raise ValueError("expected frozen 64-case manifest with ten BI queries")
    sql_dir = args.out.parent / "queries"
    sql_dir.mkdir(parents=True)
    for case in cases:
        for key, hash_key in (("sql_path", "sql_sha256"), ("baseline_sql_path", "baseline_sql_sha256")):
            if key not in case:
                continue
            source = args.base_manifest.parent / case[key]
            data = source.read_bytes()
            if hashlib.sha256(data).hexdigest() != case[hash_key]:
                raise ValueError(f"changed source SQL: {source}")
            target = sql_dir / source.name
            if target.exists() and target.read_bytes() != data:
                raise ValueError(f"query filename collision: {target}")
            target.write_bytes(data)
            case[key] = str(target.relative_to(args.out.parent))
    workload = rw.workload_for_query_set(rw.WORKLOADS["bi-sf1"], "baseline")
    rows = rw.load_experiment_rows(ROOT / "parameters/bi-sf1/experiment-benchmark.csv")
    def params(relative: str) -> dict:
        matched = rw.experiment_rows_for_query(workload, relative, rows)
        if not matched:
            raise ValueError(f"missing SF1 parameters: {relative}")
        return rw.parse_experiment_params(workload, relative, matched[0])[0]
    for name in EXPECTED:
        if name in {"bi4", "bi6", "bi9"}:
            variant = (ROOT / f"experiments/exp-3/sources/neug/cases-bi-{name}-p01-sql.cypher").read_text()
            baseline = (ROOT / f"NeuG/queries/baseline/ldbc-bi/bi-{int(name[2:])}.cypher").read_text()
            if name == "bi4":
                baseline = fill(baseline, ["2010-01-17"])
            elif name == "bi6":
                baseline = fill(baseline, ["Please_Mr._Postman"])
            else:
                baseline = fill(baseline, ["2012-09-06", "2012-12-06"] * 2)
            optimized = variant
            parameter = "exp3_p01"
        elif name == "bi10":
            p = params("bi-10.cypher")
            baseline = fill((ROOT / "NeuG/queries/baseline/ldbc-bi/bi-10.cypher").read_text(),
                            [p[k] for k in ("personId", "minPathDistance", "maxPathDistance", "country", "tagClass")])
            optimized = baseline
            parameter = "sample_index=1"
        elif name == "bi15":
            p = params("bi-15.cypher")
            rendered = bi.render("bi15", p)
            baseline, optimized = rendered["baseline"], rendered["query"]
            parameter = "sample_index=1"
        elif name == "bi19":
            p = params("bi-19.cypher")
            optimized = bi.render("bi19", p)["query"]
            baseline = fill((ROOT / "NeuG/queries/baseline/ldbc-bi/bi-19.cypher").read_text(),
                            [p["city2Id"], p["city1Id"]])
            parameter = "sample_index=1"
        else:
            p = BI20_NONEMPTY
            optimized = bi.render("bi20", p)["query"]
            baseline = fill((ROOT / "NeuG/queries/baseline/ldbc-bi/bi-20.cypher").read_text(),
                            [p["company"], p["person2Id"], p["person2Id"]])
            parameter = "company=DHL_Aero_Expreso;person2Id=32985348838678"
        identifier = "bi-" + name
        opt_path = sql_dir / f"{identifier}.cypher"
        base_path = sql_dir / f"{identifier}-baseline.cypher"
        opt_path.write_text(optimized.rstrip() + "\n")
        base_path.write_text(baseline.rstrip() + "\n")
        cases.append({"id": identifier, "workload": "bi", "query": name, "parameter": parameter,
                      "sql_path": str(opt_path.relative_to(args.out.parent)),
                      "sql_sha256": hashlib.sha256(opt_path.read_bytes()).hexdigest(),
                      "baseline_sql_path": str(base_path.relative_to(args.out.parent)),
                      "baseline_sql_sha256": hashlib.sha256(base_path.read_bytes()).hexdigest(),
                      "expected_indexes": EXPECTED[name],
                      **({"allow_pattern_agg_variables": True} if name == "bi15" else {}),
                      **({"allow_weighted_path_variables": True} if name in {"bi19", "bi20"} else {})})
    args.out.write_text(json.dumps({"cases": cases}, ensure_ascii=False, indent=2) + "\n")
    print("generated", len(cases), "cases; BI", sum(c["workload"] == "bi" for c in cases))


if __name__ == "__main__":
    main()
