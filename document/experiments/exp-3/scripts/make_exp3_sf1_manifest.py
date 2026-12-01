#!/usr/bin/env python3
"""Freeze one SF1 parameter row and rendered SQL per indexed read query."""
from __future__ import annotations
import sys

import argparse
import csv
import datetime as dt
import hashlib
import json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "experiments/_shared/scripts/benchmark"))
import re

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "NeuG/scripts/benchmark"))
import run_workload as rw
import run_tpch as tpch
import neug_experiment as exp

QUERY_DIRS = {
    "bi": ROOT / "NeuG/queries/baseline/ldbc-bi",
    "lsqb": ROOT / "NeuG/queries/baseline/lsqb",
    "finbench": ROOT / "NeuG/queries/baseline/finbench",
    "hetionet": ROOT / "NeuG/queries/baseline/hetionet",
    "tpch": ROOT / "NeuG/queries/baseline/tpch",
}
INDEX_DIRS = {name: ROOT / "NeuG/queries/index" / ("ldbc-bi" if name == "bi" else name)
              for name in QUERY_DIRS}
PARAMETERS = {
    "bi": ROOT / "parameters/bi-sf1/experiment-benchmark.csv",
    "finbench": ROOT / "parameters/finbench-sf1/experiment-benchmark.csv",
}
EXTRA_BI_DEFAULTS = {
    "dateAStart": dt.datetime(2010, 1, 1), "dateAEnd": dt.datetime(2012, 1, 1),
    "dateBStart": dt.datetime(2010, 1, 1), "dateBEnd": dt.datetime(2012, 1, 1),
    "windowStart": dt.datetime(2010, 1, 1), "windowMid": dt.datetime(2011, 1, 1),
    "windowEnd": dt.datetime(2012, 1, 1),
}


def cypher_value(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dt.datetime):
        return "TIMESTAMP('" + value.isoformat(sep=" ") + "')"
    if isinstance(value, dt.date):
        return "DATE('" + value.isoformat() + "')"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "[" + ",".join(cypher_value(item) for item in value) + "]"
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    raise TypeError(f"unsupported query parameter: {type(value).__name__}")


def render_dollars(sql: str, params: dict) -> str:
    def replace(match: re.Match) -> str:
        key = match[1]
        if key not in params:
            raise ValueError(f"missing ${key}")
        return cypher_value(params[key])
    return re.sub(r"\$([A-Za-z_]\w*)", replace, sql)


def index_for(workload: str, path: Path) -> Path | None:
    if workload == "hetionet":
        candidate = INDEX_DIRS[workload] / path.stem / "index.cypher"
    elif workload == "finbench":
        match = re.fullmatch(r"(tcr|tsr)-(\d+)", path.stem)
        candidate = INDEX_DIRS[workload] / f"{match[1]}{int(match[2])}" / "index.cypher" if match else None
    else:
        key = path.stem.replace('-', '')
        candidate = INDEX_DIRS[workload] / key / "index.cypher"
    return candidate if candidate and candidate.is_file() else None


def query_paths(workload: str, include_unindexed: bool = False, all_indexed: bool = False):
    root = QUERY_DIRS[workload]
    files = sorted(root.glob("*.cypher"))
    if workload == "finbench" and not (include_unindexed or all_indexed):
        selected = {"tcr-6", "tcr-7", "tcr-9", "tcr-10", "tcr-11", "tcr-13"}
        files = [path for path in files if path.stem in selected]
    elif workload == "finbench" and include_unindexed:
        # Rewrite timing is a read-only experiment. The tw-* workload mutates
        # the shared database and must be run against separate disposable DBs.
        files = [path for path in files if not path.stem.startswith("tw-")]
    return files


def render_query(workload: str, path: Path, parameters: dict, tpch_params: dict,
                 sql_override: Path | None = None) -> tuple[str, str]:
    raw = rw.strip_query(path.read_text())
    if workload == "tpch":
        number = int(path.stem[1:])
        return tpch.render(raw, tpch_params[number]), "sample_index=1"
    if workload in {"bi", "finbench"}:
        name = "bi-sf1" if workload == "bi" else "finbench-sf1"
        base = rw.WORKLOADS[name]
        selected = rw.workload_for_query_set(base, "baseline")
        relative = rw.rel_path(selected, path)
        matched = rw.experiment_rows_for_query(selected, relative, parameters[workload])
        if workload == "bi" and path.stem in {"bi-2", "bi-13"}:
            chosen = [row for row in matched if row["sample_index"] == 10]
            if not chosen:
                raise ValueError(f"missing database-matched sample 10: {relative}")
            matched = chosen
        if matched:
            row_params, row_display = rw.parse_experiment_params(selected, relative, matched[0])
            defaults = rw.default_params_for(name)
            if workload == "bi":
                defaults.update(EXTRA_BI_DEFAULTS)
            override = ({**defaults, **row_params}, {**defaults, **row_display})
            if workload == "bi" and path.stem == "bi-2":
                start = dt.datetime.fromisoformat(str(row_display["date"]).replace("Z", "+00:00"))
                windows = {"windowStart": start, "windowMid": start + dt.timedelta(days=100),
                           "windowEnd": start + dt.timedelta(days=200)}
                override = ({**override[0], **windows}, {**override[1], **windows})
            if workload == "bi" and path.stem == "bi-16":
                dates = {}
                for letter in "AB":
                    start = dt.datetime.combine(dt.date.fromisoformat(str(row_display["date" + letter])), dt.time())
                    dates.update({"date" + letter + "Start": start,
                                  "date" + letter + "End": start + dt.timedelta(days=1)})
                override = ({**override[0], **dates}, {**override[1], **dates})
            marker = f"sample_index={matched[0]['sample_index']}"
        else:
            defaults = rw.default_params_for(name)
            if workload == "bi":
                defaults.update(EXTRA_BI_DEFAULTS)
            override = (defaults, defaults)
            marker = "fixed_default"
        prepared, error = rw.prepare_query_run(selected, path, "execute", False, None, None,
                                                None, 1, 1, parameter_override=override)
        if error or prepared is None:
            raise ValueError(f"cannot render {workload}/{relative}: {error}")
        if sql_override is not None:
            return render_dollars(rw.strip_query(sql_override.read_text()), prepared["params"]), marker
        if workload == "finbench" and path.stem in {
            "tcr-6", "tcr-7", "tcr-9", "tcr-10", "tcr-11", "tcr-13"
        }:
            frozen = exp.read(ROOT / "experiments/exp-3/sources/finbench-queries.json")
            query_name = path.stem.replace("-", "").upper()
            return render_dollars(exp.text(frozen[query_name]), prepared["params"]), marker
        return render_dollars(prepared["runnable"], prepared["params"]), marker
    if re.search(r"\$[A-Za-z_]\w*|\{\}", raw):
        raise ValueError(f"unrendered parameters: {path}")
    return raw, "none"


def targets(path: Path) -> list[str]:
    sql = path.read_text()
    parameter_setup = path.with_name("parameter.cypher")
    if parameter_setup.is_file():
        sql += "\n" + parameter_setup.read_text()
    result = []
    for table, properties in re.findall(r"(?i)\bFILL\s+(\w+)\s*\(([^)]*)\)", sql):
        props = [part.strip() for part in properties.split(",") if part.strip()]
        result.append("fill_" + table + "_" + "_".join(props))
    if not result:
        raise ValueError(f"index setup lacks FILL targets: {path}")
    return sorted(set(result))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new manifest path; SQL is written beside it")
    parser.add_argument("--include-unindexed", action="store_true",
                        help="include every baseline query, including those without an index definition")
    parser.add_argument("--all-indexed", action="store_true",
                        help="include all indexed queries, including additional FinBench definitions")
    args = parser.parse_args()
    if args.out.exists():
        raise ValueError("use a new output path")
    parameters = {name: rw.load_experiment_rows(path) for name, path in PARAMETERS.items()}
    tpch_params = tpch.load_params("1", 1)
    cases = []
    args.out.parent.mkdir(parents=True, exist_ok=True)
    sql_dir = args.out.parent / "queries"
    sql_dir.mkdir(exist_ok=True)
    for workload in QUERY_DIRS:
        for source in query_paths(workload, args.include_unindexed, args.all_indexed):
            setup = index_for(workload, source)
            if setup is None and not args.include_unindexed:
                continue
            query = source.stem
            baseline_source = None
            if workload == "lsqb" and query in {"q6", "q7"}:
                # These indexed forms expose the covered suffix while the
                # original query remains the independent result reference.
                baseline_source = source
                source = ROOT / "NeuG/queries/optimized/lsqb" / (query + ".cypher")
            identifier = f"{workload}-{query}"
            optimized = None
            sql, parameter = render_query(workload, source, parameters, tpch_params, optimized)
            file = sql_dir / (identifier + ".cypher")
            if file.exists():
                raise ValueError(f"duplicate query id: {identifier}")
            file.write_text(sql + "\n")
            case = {"id": identifier, "workload": workload, "query": query,
                          "parameter": parameter, "sql_path": str(file.relative_to(args.out.parent)),
                          "sql_sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
                          "index_setup": str(setup.relative_to(ROOT)) if setup else None,
                          "expected_indexes": targets(setup) if setup else []}
            if baseline_source is not None:
                baseline_sql, _ = render_query(workload, baseline_source, parameters, tpch_params)
                if workload == "finbench" and query in {"tcr-12", "tsr-2", "tsr-3", "tsr-4", "tsr-5"}:
                    # FinBench supplies epoch-millisecond timestamps. Render
                    # their Cypher type explicitly, matching the index's time
                    # window and preserving the query's intended semantics.
                    baseline_sql = baseline_sql.replace("1627020616747", "TIMESTAMP('2021-07-23 06:10:16.747')")
                    baseline_sql = baseline_sql.replace("1669690342640", "TIMESTAMP('2022-11-29 02:52:22.640')")
                baseline_file = sql_dir / (identifier + "-baseline.cypher")
                baseline_file.write_text(baseline_sql + "\n")
                case["baseline_sql_path"] = str(baseline_file.relative_to(args.out.parent))
                case["baseline_sql_sha256"] = hashlib.sha256(baseline_file.read_bytes()).hexdigest()
            cases.append(case)
    args.out.write_text(json.dumps({"cases": cases}, ensure_ascii=False, indent=2) + "\n")
    print("generated", len(cases), "query cases:",
          {name: sum(case["workload"] == name for case in cases) for name in QUERY_DIRS})


if __name__ == "__main__":
    main()
