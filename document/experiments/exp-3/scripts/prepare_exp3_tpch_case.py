#!/usr/bin/env python3
"""Write the index setup for one TPC-H Exp3 manifest case."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "NeuG/scripts/benchmark"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_tpch as tpch

from prepare_exp3_tpch import index_sql


def frozen_parameters(case: dict, manifest: Path, query: int) -> dict:
    """Recover exact values used by the frozen query, even if parameter CSVs change."""
    frozen = (manifest.parent / case["sql_path"]).read_text()
    if hashlib.sha256(frozen.encode()).hexdigest() != case["sql_sha256"]:
        raise ValueError(f"frozen query changed: {case['id']}")
    template = (ROOT / f"NeuG/queries/optimized/tpch/q{query}.cypher").read_text()
    pieces = re.split(r"(\$[A-Za-z_]\w*)", template)
    literal = r"(?:'(?:\\.|''|[^'\\])*'|-?\d+(?:\.\d+)?)"
    seen: set[str] = set()
    pattern: list[str] = []
    for piece in pieces:
        if piece.startswith("$") and re.fullmatch(r"\$[A-Za-z_]\w*", piece):
            name = piece[1:]
            if name in seen:
                pattern.append(f"(?P={name})")
            else:
                pattern.append(f"(?P<{name}>{literal})")
                seen.add(name)
        else:
            pattern.append(re.escape(piece))
    match = re.fullmatch("".join(pattern), frozen, flags=re.S)
    if match is None:
        raise ValueError(f"frozen query does not match TPC-H template: {case['id']}")
    params = {key: ast.literal_eval(value) for key, value in match.groupdict().items()}
    if tpch.render(template, params) != frozen:
        raise ValueError(f"could not reconstruct frozen parameters: {case['id']}")
    return params


def case_sql(case_id: str, manifest: Path) -> str:
    cases = json.loads(manifest.read_text())["cases"]
    matches = [case for case in cases if case["id"] == case_id]
    if len(matches) != 1:
        raise ValueError(f"expected one manifest case for {case_id}, found {len(matches)}")
    case = matches[0]
    if case["workload"] != "tpch":
        raise ValueError(f"{case_id} is not a TPC-H case")
    query_match = re.fullmatch(r"q(\d+)", case["query"])
    sample_match = re.fullmatch(r"sample_index=(\d+)", case["parameter"])
    if not query_match or not sample_match:
        raise ValueError(f"unsupported TPC-H query or parameter: {case_id}")
    query, sample = int(query_match.group(1)), int(sample_match.group(1))
    expected = f"NeuG/queries/index/tpch/q{query}/index.cypher"
    if case["index_setup"] != expected or case_id != f"tpch-q{query}":
        raise ValueError(f"unexpected TPC-H index path or case ID: {case_id}")
    directory = ROOT / f"NeuG/queries/index/tpch/q{query}"
    sql = index_sql((directory / "index.cypher").read_text(), f"q{query}")
    parameter_file = directory / "parameter.cypher"
    if parameter_file.is_file():
        params = frozen_parameters(case, manifest, query)
        parameter_sql = tpch.fill_template(query, parameter_file.read_text(), params)
        sql += "\n" + index_sql(parameter_sql, f"q{query}_parameter_s{sample}")
    return sql


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case-id", required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out-sql", type=Path, required=True)
    args = parser.parse_args()
    args.out_sql.parent.mkdir(parents=True, exist_ok=True)
    args.out_sql.write_text(case_sql(args.case_id, args.manifest))


if __name__ == "__main__":
    main()
