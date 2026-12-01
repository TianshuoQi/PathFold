#!/usr/bin/env python3
"""Merge accepted NeuG TPC-H query results into Exp6 delivery tables."""

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
QUERIES = (2, 3, 4, 5, 7, 8, 10, 11, 12, 13, 14, 15, 18, 19, 20)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def accepted_run(root: Path, sf: int, run_id: str) -> tuple[dict[str, float], dict]:
    base = root / f"experiments/exp6/neug/tpch-sf{sf}"
    run = base / "runs" / run_id
    metadata = json.loads((run / "run.json").read_text())
    source = json.loads((base / "import-provenance.json").read_text())
    params = REPO / f"parameters/tpch-sf{sf}/experiment-benchmark.csv"
    if (metadata["dataset"] != f"tpch-sf{sf}" or metadata["purpose"] != "formal"
            or metadata.get("optimized_only") is not True
            or (metadata["cases"], metadata["warmups"], metadata["repetitions"]) != (10, 1, 3)
            or (metadata["neug_threads"], metadata["neug_setup_threads"], metadata["import_threads"]) != (1, 64, 64)
            or metadata.get("neug_skip_fill_maintainers") is not True
            or metadata["parameter_sha256"] != digest(params)
            or source["dataset"] != f"tpch-sf{sf}" or len(source["source_sha256"]) != 18):
        raise ValueError(f"SF{sf}: run or input provenance differs from protocol")
    rows = json.loads((run / "acceptance.json").read_text())
    if len(rows) != 15 or {r["query"] for r in rows} != {f"Q{q}" for q in QUERIES}:
        raise ValueError(f"SF{sf}: incomplete acceptance")
    if (run / "baseline/samples.jsonl").exists():
        raise ValueError(f"SF{sf}: baseline samples found in optimized-only run")
    result = {}
    for row in rows:
        if (row["correctness"] != "REPETITION_PASS" or
                row["baseline_comparison"] != "NOT_RUN" or
                not row["formal_optimized_eligible"]):
            raise ValueError(f"SF{sf}/{row['query']}: not accepted")
        result[row["query"]] = row["optimized_seconds"]
    for side in ("optimized",):
        records = [json.loads(line) for line in (run / side / "samples.jsonl").open()]
        keys = {(r["query"], r["sample"], r["phase"], r["iteration"]) for r in records}
        expected = {(q, sample, phase, iteration)
                    for q in QUERIES for sample in range(1, 11)
                    for phase, count in (("warmup", 1), ("performance", 3))
                    for iteration in range(1, count + 1)}
        if len(records) != 600 or keys != expected:
            raise ValueError(f"SF{sf}/{side}: incomplete or duplicate samples")
        if side == "optimized":
            for q in QUERIES:
                values = [r["seconds"] for r in records if r["query"] == q and r["phase"] == "performance"]
                if not math.isclose(sum(values) / 30, result[f"Q{q}"], rel_tol=1e-12):
                    raise ValueError(f"SF{sf}/Q{q}: mean differs from formal samples")
    return result, {"run_id": run_id, "run": str(run), "library_sha256": metadata["neug_library_sha256"],
                    "parameter_sha256": metadata["parameter_sha256"], "input_sha256": source["source_sha256"],
                    "query_threads": 1, "fill_threads": 64, "import_threads": 64}


def detailed_results_and_samples(provenance: dict) -> tuple[list[dict], list[dict]]:
    """Keep the accepted optimized result and every labelled formal/warmup sample."""
    details, samples = [], []
    for sf in (1, 3, 10, 30):
        info = provenance[str(sf)]
        run = Path(info["run"])
        accepted = {r["query"]: r for r in json.loads((run / "acceptance.json").read_text())}
        sources = json.loads((run / "sources.json").read_text())
        raw = [json.loads(line) for line in (run / "optimized/samples.jsonl").open()]
        by_query = {f"Q{q}": [] for q in QUERIES}
        for row in raw:
            query = f"Q{row['query']}"
            by_query[query].append(row)
            samples.append({
                "dataset": f"tpch-sf{sf}", "system": "neug", "query": query,
                "side": "optimized", "parameter": row["sample"],
                "phase": row["phase"], "iteration": row["iteration"],
                "seconds": row["seconds"], "result_rows": len(row["rows"]),
                "run_id": info["run_id"], "library_sha256": info["library_sha256"],
                "query_sha256": row["query_sha256"],
            })
        for q in QUERIES:
            key = f"Q{q}"
            rows = by_query[key]
            formal = [r for r in rows if r["phase"] == "performance"]
            warmup = [r for r in rows if r["phase"] == "warmup"]
            if len(formal) != 30 or len(warmup) != 10:
                raise ValueError(f"SF{sf}/{key}: detailed sample count differs from protocol")
            query_sha = sources[f"NeuG/queries/optimized/tpch/q{q}.cypher"]
            if {r["query_sha256"] for r in rows} != {query_sha}:
                raise ValueError(f"SF{sf}/{key}: sample query source differs from recorded source")
            details.append({
                "dataset": f"tpch-sf{sf}", "system": "neug", "query": key,
                "optimized_seconds": accepted[key]["optimized_seconds"],
                "repetition_check": accepted[key]["correctness"],
                "baseline_comparison": accepted[key]["baseline_comparison"],
                "formal_optimized_eligible": accepted[key]["formal_optimized_eligible"],
                "parameter_groups": 10, "query_threads": info["query_threads"],
                "fill_threads": info["fill_threads"],
                "import_threads": info["import_threads"],
                "warmup_samples": len(warmup), "optimized_samples": len(formal),
                "empty_parameter_groups": json.dumps(sorted({
                    r["sample"] for r in rows if not r["rows"]
                }), separators=(",", ":")),
                "run_id": info["run_id"], "library_sha256": info["library_sha256"],
                "query_sha256": query_sha,
                "parameter_sha256": info["parameter_sha256"],
            })
    return details, samples


def merge_csv(path: Path, additions: list[dict], bi_count: int,
              extra_fields: tuple[str, ...] = ()) -> None:
    """Retain the accepted BI rows and replace TPC-H rows on each regeneration."""
    with path.open(newline="") as handle:
        reader = csv.DictReader(handle)
        fields = list(reader.fieldnames or ())
        original = list(reader)
    if "query" not in fields or not all(field in fields + list(extra_fields)
                                        for row in additions for field in row):
        raise ValueError(f"{path}: delivery schema does not cover new results")
    bi = [row for row in original if row["query"].startswith("BI")]
    if len(bi) != bi_count or len(original) != len(bi) + sum(
            row["query"].startswith("Q") for row in original):
        raise ValueError(f"{path}: existing BI delivery is incomplete or has unexpected rows")
    fields += [field for field in extra_fields if field not in fields]
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(bi + additions)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--sf1-run-id", required=True)
    parser.add_argument("--sf3-run-id", required=True)
    parser.add_argument("--sf10-run-id", required=True)
    parser.add_argument("--sf30-run-id", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    data, provenance = {}, {}
    scales = (1, 3, 10, 30)
    for sf in scales:
        data[sf], provenance[str(sf)] = accepted_run(args.root, sf, getattr(args, f"sf{sf}_run_id"))
    if len({provenance[str(sf)]["library_sha256"] for sf in scales}) != 1:
        raise ValueError("Exp6 scale runs use different NeuG libraries")
    details, samples = detailed_results_and_samples(provenance)
    result_rows = [dict(query=f"Q{q}", **{
        f"sf{sf}": f"{data[sf][f'Q{q}']:.3f}" for sf in scales}) for q in QUERIES]
    merge_csv(args.output_dir / "results.csv", result_rows, 17)
    sample_rows = [{"scale": row["dataset"].removeprefix("tpch-"),
                    "query": row["query"], "parameter": row["parameter"],
                    "phase": row["phase"], "iteration": row["iteration"],
                    "seconds": row["seconds"], "result_rows": row["result_rows"]}
                   for row in samples]
    merge_csv(args.output_dir / "samples.csv", sample_rows, 2720)
    common_rows, provenance_rows = [], []
    for row in details:
        sf = row["dataset"].removeprefix("tpch-sf")
        info = provenance[sf]
        source = {
            "scale": f"sf{sf}", "query": row["query"], "source_run": info["run"],
            "parameter_source": str(REPO / f"parameters/tpch-sf{sf}/experiment-benchmark.csv"),
            "parameter_source_sha256": info["parameter_sha256"], "engine_commit": "",
            "library_sha256": info["library_sha256"],
            "query_threads": info["query_threads"], "fill_threads": info["fill_threads"],
            "parameter_groups": 10, "warmups": 1, "repetitions": 3,
            "validation": "REPETITION_PASS;baseline=NOT_RUN",
        }
        common_rows.append(dict(source, optimized_seconds=row["optimized_seconds"]))
        provenance_rows.append(dict(source,
            baseline_comparison=row["baseline_comparison"],
            formal_optimized_eligible=row["formal_optimized_eligible"],
            import_threads=info["import_threads"], query_sha256=row["query_sha256"],
            import_manifest_sha256=digest(Path(info["run"]).parent.parent / "import-provenance.json")))
    merge_csv(args.output_dir / "query-times.csv", common_rows, 68)
    merge_csv(args.output_dir / "provenance.csv", provenance_rows, 68,
              ("baseline_comparison", "formal_optimized_eligible", "import_threads",
               "query_sha256", "import_manifest_sha256"))
    print(args.output_dir / "query-times.csv")


if __name__ == "__main__":
    main()
