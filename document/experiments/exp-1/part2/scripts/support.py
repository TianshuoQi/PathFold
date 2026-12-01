#!/usr/bin/env python3
"""Shared sample and parameter checks for Exp1 Part2."""
from __future__ import annotations
import hashlib
import json
import sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[4]
HERE=ROOT/'experiments/exp-1/part2'
sys.path.insert(0,str(ROOT/'experiments/_shared/scripts/benchmark'))
import run_exp1_part1 as exp1
import run_query_speedup as common
QUERIES=(2,3,4,5,6,8,9,10,11,12,13,14,15,16,17,19,20)

def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def record(path: Path, value: dict) -> None:
    common.emit(path, value)
    print(json.dumps({k: v for k, v in value.items() if k != "rows"}, ensure_ascii=False), flush=True)


def all_cases(dataset: str = 'bi-sf10') -> dict[int, list[dict]]:
    if dataset not in ('bi-sf1', 'bi-sf10'):
        raise ValueError(f'unsupported BI view comparison dataset: {dataset}')
    rows = exp1.collect_parameters(dataset, QUERIES)
    cases = {q: [row for row in rows if row["query"] == f"bi-{q}"] for q in QUERIES}
    for q, group in cases.items():
        if len(group) != 10 or {int(row["sample_index"]) for row in group} != set(range(1, 11)):
            raise ValueError(f"BI{q} must have exactly ten authoritative parameters")
    return cases


def load_reference(run: Path, queries: list[int], cases: dict[int, list[dict]],
                   dataset: str = 'bi-sf10', *, require_complete: bool = True) -> tuple[dict, dict]:
    run = run.resolve()
    meta_file = run / "run.json"
    sample_file = run / "baseline/samples.jsonl"
    if not meta_file.is_file() or not sample_file.is_file():
        raise ValueError("independent Neo4j baseline run.json or baseline/samples.jsonl missing")
    meta = json.loads(meta_file.read_text())
    csv = ROOT / f"parameters/{dataset}/experiment-benchmark.csv"
    purpose = 'formal-exp1' if dataset == 'bi-sf10' else 'protocol-validation'
    if (meta.get("dataset"), meta.get("system"), meta.get("cases"),
        meta.get("warmups"), meta.get("repetitions"), meta.get("purpose")) != (
            dataset, "neo4j", 10, 1, 3, purpose):
        raise ValueError(f"baseline run does not follow the {dataset} 10×(1+3) protocol")
    if dataset == 'bi-sf10':
        root_dir = meta.get('root_dir')
        if (not root_dir or meta.get('formal_comparison_eligible') is not True or
            not run.is_relative_to(Path(root_dir).resolve() /
                                   'experiments/exp1/part2/neo4j/bi-sf10/runs')):
            raise ValueError('SF10 baseline reference is not an eligible Part2 run')
    if meta.get("parameter_source_sha256") != digest(csv):
        raise ValueError("baseline run used a different authoritative parameter CSV")
    if not set(queries) <= set(meta.get("measured_queries", [])):
        raise ValueError("baseline run did not measure every selected query")
    expected = {}
    for q in queries:
        source = exp1.source_file('neo4j', 'baseline', q)
        source_hash = digest(source)
        rows = cases[q]
        if len(rows) != 10 or {int(r["sample_index"]) for r in rows} != set(range(1, 11)):
            raise ValueError(f"BI{q}: authoritative parameter set is not exactly ten cases")
        for row in rows:
            parameter = int(row["sample_index"])
            for phase, iterations in (("warmup", (1,)), ("performance", (1, 2, 3))):
                for iteration in iterations:
                    expected[(q, parameter, phase, iteration)] = (
                        json.loads(row["parameters"]), source_hash)
    samples = {}
    with sample_file.open() as handle:
        for line in handle:
            item = json.loads(line)
            if not item.get("query", "").startswith("BI"):
                continue
            try:
                q = int(item["query"][2:])
            except ValueError:
                continue
            if q not in queries:
                continue
            key = (q, item["parameter"], item["phase"], item["iteration"])
            if key not in expected or key in samples:
                raise ValueError(f"unexpected or duplicate baseline sample: {key}")
            params, source_hash = expected[key]
            if item.get("parameters") != params or item.get("query_sha256") != source_hash:
                raise ValueError(f"baseline sample parameter/source mismatch: {key}")
            if not isinstance(item.get("rows"), list) or item.get("seconds", 0) <= 0:
                raise ValueError(f"baseline sample incomplete: {key}")
            samples[key] = item
    if require_complete and set(samples) != set(expected):
        raise ValueError(f"baseline sample coverage incomplete: {len(samples)}/{len(expected)}")
    identity = {"run": str(run), "run_json_sha256": digest(meta_file),
                "samples_sha256": digest(sample_file), "parameter_csv_sha256": digest(csv),
                "samples": len(samples)}
    if not require_complete:
        identity.update(coverage_complete=set(samples) == set(expected),
                        expected_samples=len(expected),
                        missing_samples=len(expected) - len(samples))
    return samples, identity


def read_samples(path: Path, side: str, cases: dict,
                 dataset: str = 'bi-sf10') -> dict:
    if dataset not in ('bi-sf1', 'bi-sf10'):
        raise ValueError(f'unsupported BI view comparison dataset: {dataset}')
    if not path.is_file():
        raise ValueError(f"{side} sample file missing: {path}")
    expected = {(q, p, phase, iteration)
                for q in QUERIES for p in range(1, 11)
                for phase, iterations in (("warmup", (1,)), ("performance", (1, 2, 3)))
                for iteration in iterations}
    params = {(q, int(row["sample_index"])): json.loads(row["parameters"])
              for q, rows in cases.items() for row in rows}
    found = {}
    with path.open() as handle:
        for line in handle:
            item = json.loads(line)
            name = item.get("query", "")
            if name not in {f"BI{q}" for q in QUERIES}:
                continue
            q = int(name[2:])
            key = (q, item["parameter"], item["phase"], item["iteration"])
            if key not in expected or key in found:
                raise ValueError(f"{side}: unexpected/duplicate sample {key}")
            if item.get("parameters") != params[q, item["parameter"]]:
                raise ValueError(f"{side}: parameter mismatch {key}")
            if not isinstance(item.get("rows"), list) or item.get("seconds", 0) <= 0:
                raise ValueError(f"{side}: invalid result/time {key}")
            found[key] = item
    if set(found) != expected:
        raise ValueError(f"{side}: incomplete sample coverage {len(found)}/{len(expected)}")
    return found
