#!/usr/bin/env python3
"""Enumerate Hetionet candidate indexes from a single query-history file.

Uses the real NeuG parser, binder and candidate checker. No graph data is read
and no indexes are created. Only Python's standard library is required here.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile


NEUG_DOCS = Path(__file__).resolve().parents[2]
PROFILE_DIR = NEUG_DOCS / "config/index-enumeration/hetionet"


def digest(value: str | bytes) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def serialized(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def history_rows(path: Path):
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as handle:
            first_line = handle.readline()
            handle.seek(0)
            delimiter = "|" if first_line.count("|") > first_line.count(",") else ","
            yield from csv.DictReader(handle, delimiter=delimiter)
    elif path.suffix.lower() == ".jsonl":
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if line.strip():
                yield json.loads(line)
    else:
        data = read_json(path)
        if isinstance(data, dict):
            if data.get("dataset", "hetionet") != "hetionet":
                raise ValueError("History dataset must be hetionet")
            data = data["history"]
        if not isinstance(data, list):
            raise ValueError("History JSON must be an array or contain a history array")
        yield from data


def parameter_types(values: dict, declared: dict) -> dict:
    types = dict(declared)
    if set(types) - values.keys():
        raise ValueError("Declared parameters need values in the history record")
    for name, value in values.items():
        if name in types:
            continue
        if isinstance(value, bool):
            types[name] = "BOOL"
        elif isinstance(value, int):
            types[name] = "INT64"
        elif isinstance(value, float):
            types[name] = "DOUBLE"
        elif isinstance(value, str):
            types[name] = "STRING"
        else:
            raise ValueError(f"Declare parameter_types for NULL or complex parameter {name!r}")
    if any(not isinstance(t, str) for t in types.values()):
        raise ValueError("Parameter types must be strings")
    return types


def prepare(history: Path) -> dict:
    profile_path = PROFILE_DIR / "profile.json"
    profile = read_json(profile_path)
    catalog_path = PROFILE_DIR / "catalog.json"
    catalog = read_json(catalog_path)
    schema = PROFILE_DIR / profile["schema"]
    job = {k: copy.deepcopy(profile[k]) for k in ("constraints", "limits", "carriers")}
    job["schema"] = str(schema.resolve())
    groups, ids, skipped, resolutions = {}, set(), [], []
    row_count = 0
    for row_count, row in enumerate(history_rows(history), 1):
        if isinstance(row, str):
            row = {"cypher": row}
        if not isinstance(row, dict):
            raise ValueError(f"History row {row_count} must be a string or object")
        rid = str(row.get("execution_id") or f"row-{row_count}")
        if rid in ids:
            raise ValueError(f"Duplicate execution_id: {rid}")
        ids.add(rid)
        reason = None
        if row.get("workload") not in (None, "", "hetionet"):
            reason = "different_dataset"
        elif row.get("variant") not in (None, "", "baseline"):
            reason = "non_baseline_variant"
        elif row.get("phase") not in (None, "", "execution", "performance"):
            reason = "non_workload_phase"
        if reason:
            skipped.append({"record": rid, "reason": reason})
            continue
        count = row.get("count", 1)
        if isinstance(count, bool) or not str(count).isdigit() or int(count) < 1:
            raise ValueError(f"count must be a positive integer: {rid}")
        cypher = row.get("cypher")
        name = row.get("query_id") or row.get("template_id") or row.get("query")
        if cypher is None:
            if name not in catalog["templates"]:
                raise ValueError(f"Unknown query {name!r}; include its Cypher in history row {rid}")
            spec = catalog["templates"][name]
            source = PROFILE_DIR / catalog["root"] / spec["file"]
            cypher = source.read_text(encoding="utf-8")
            if digest(cypher) != spec["sha256"]:
                raise ValueError(f"Registered Hetionet query changed: {name}")
            resolutions.append({"record": rid, "query": name, "sha256": spec["sha256"],
                                "historical_version_verified": bool(row.get("query_sha256"))})
        if not isinstance(cypher, str) or not cypher.strip():
            raise ValueError(f"Missing Cypher in history row {rid}")
        if row.get("query_sha256") and row["query_sha256"] != digest(cypher):
            raise ValueError(f"Query hash mismatch: {rid}")
        params = row.get("parameters") or {}
        declared = row.get("parameter_types") or {}
        if isinstance(params, str):
            params = json.loads(params)
        if isinstance(declared, str):
            declared = json.loads(declared)
        if not isinstance(params, dict) or not isinstance(declared, dict):
            raise ValueError(f"parameters and parameter_types must be objects: {rid}")
        types = parameter_types(params, declared)
        signature = serialized([cypher, types])
        qid = "Q-" + digest(signature)
        group = groups.setdefault(qid, {"id": qid, "cypher": cypher,
                                       "parameter_types": types, "names": [], "executions": []})
        name = str(name or qid)
        if name not in group["names"]:
            group["names"].append(name)
        group["executions"].append({"id": rid, "count": int(count), "parameters": params})
    job["queries"] = sorted(groups.values(), key=lambda q: q["id"])
    for q in job["queries"]:
        q["names"].sort()
        q["executions"].sort(key=lambda e: e["id"])
    job["history_metadata"] = {
        "source": str(history.resolve()), "sha256": digest(history.read_bytes()),
        "rows": row_count, "skipped": skipped, "catalog_resolutions": resolutions,
        "execution_count": sum(e["count"] for q in job["queries"] for e in q["executions"]),
        "profile_sha256": digest(profile_path.read_bytes()),
        "schema_sha256": digest(schema.read_bytes()),
        "catalog_sha256": digest(catalog_path.read_bytes()),
        "frequency_policy": "Sum explicit execution counts; exclude warmup/setup and optimized variants. Benchmark repeats remain benchmark executions.",
    }
    job["scope"] = profile["scope"]
    job["storage_contract"] = profile["storage_contract"]
    return job


def proper_subpaths(use: dict) -> bool:
    covered = [set(r["covered_relationships"]) for r in use["reads"]]
    all_edges = set(use["remaining_relationships"])
    for edges in covered:
        all_edges.update(edges)
    return bool(covered) and all(edges and edges < all_edges for edges in covered)


def export_candidates(raw: dict, job: dict) -> dict:
    # Keep complete witnesses: removing one read from a valid combination would
    # incorrectly claim that its remaining candidates can be used independently.
    selected = [u for u in raw["uses"] if proper_subpaths(u)]
    definitions = {c["definition_key"]: c for c in raw["candidates"]}
    ids = {key: "I-" + digest(key) for u in selected for key in u["definitions"]}
    queries = {q["id"]: q for q in job["queries"]}
    usages, per_candidate, per_stage = [], {}, {}
    for original in selected:
        u = copy.deepcopy(original)
        keys = u.pop("definitions")
        u["candidate_ids"] = [ids[k] for k in keys]
        qid = u["source"].split("/", 1)[0]
        if qid not in queries:
            raise ValueError(f"Unknown usage source: {u['source']}")
        u["query_id"] = qid
        u["query_names"] = queries[qid]["names"]
        u["id"] = "U-" + digest(serialized(u))
        usages.append(u)
        per_stage.setdefault(u["source"], set()).update(keys)
        for key in set(keys):
            entry = per_candidate.setdefault(key, {"queries": set(), "uses": set(),
                                                   "carriers": set()})
            entry["queries"].add(qid)
            entry["uses"].add(u["id"])
            for k, read in zip(keys, u["reads"]):
                if k == key:
                    entry["carriers"].update(read["carriers"])
    candidates = []
    for key in sorted(ids, key=ids.get):
        c = copy.deepcopy(definitions[key])
        c["id"] = ids[key]
        c["kind"] = ("projection", "aggregate", "complete_aggregate", "existence", "endpoint_mapping")[c["kind"]]
        for i, column in enumerate(c["columns"]):
            column["name"] = f"value_{i}"
            column["kind"] = ("projection", "count_rows", "count_non_null", "sum", "average",
                              "destination_id", "minimum", "maximum")[column["kind"]]
        entry = per_candidate[key]
        c["query_ids"] = sorted(entry["queries"])
        c["query_names"] = sorted({n for q in c["query_ids"] for n in queries[q]["names"]})
        c["usage_ids"] = sorted(entry["uses"])
        c["carrier_ids"] = sorted(entry["carriers"])
        c["history_execution_count"] = sum(
            e["count"] for q in c["query_ids"] for e in queries[q]["executions"])
        candidates.append(c)
    coverage = copy.deepcopy(raw["coverage"])
    for row in coverage:
        row["engine_status"] = row["status"]
        row["engine_candidates"] = row.get("candidates")
        row["query_names"] = queries[row["query"]]["names"]
        keys = per_stage.get(row["source"], set())
        if row["status"] == "candidates":
            row["status"] = "candidates" if keys else "no_candidate"
            row["candidates"] = len(keys)
            if not keys:
                row.setdefault("reasons", []).append("No candidate use remains in proper-subpath scope")
    return {
        "format_version": 1, "dataset": "hetionet",
        "candidate_count": len(candidates), "candidates": candidates,
        "uses": sorted({u["id"]: u for u in usages}.values(), key=lambda u: u["id"]),
        "coverage": coverage, "queries": job["queries"],
        "enumeration": {"scope": job["scope"], "limits": job["limits"],
                        "constraints": job["constraints"], "carriers": job["carriers"],
                        "storage_contract": job["storage_contract"],
                        "engine_candidate_count": len(raw["candidates"]),
                        "truncated": any(r.get("truncated", False) for r in coverage)},
        "history": job["history_metadata"],
    }


def find_engine(explicit: Path | None = None) -> Path:
    configured = explicit or os.environ.get("NEUG_ENUMERATION_ENGINE")
    if configured:
        engine = Path(configured).expanduser().resolve()
        if not engine.is_file() or not os.access(engine, os.X_OK):
            raise ValueError(f"Enumeration engine is not executable: {engine}")
        return engine
    repo = Path(__file__).resolve().parents[5]  # the PathFold source tree
    for build in (repo / "build",):
        engine = build / "examples/cpp/enumerate_bi_history"
        if engine.is_file() and os.access(engine, os.X_OK):
            return engine.resolve()
    raise ValueError("Set NEUG_ENUMERATION_ENGINE to the built enumerate_bi_history executable")


def enumerate_history(history: Path, engine: Path) -> dict:
    job = prepare(history)
    if job["queries"]:
        with tempfile.TemporaryDirectory(prefix="hetionet-enumeration-") as directory:
            prepared, result = Path(directory) / "input.json", Path(directory) / "result.json"
            prepared.write_text(serialized(job), encoding="utf-8")
            subprocess.run([str(engine), str(prepared), str(result)], check=True)
            raw = read_json(result)
    else:
        raw = {"candidates": [], "uses": [], "coverage": []}
    out = export_candidates(raw, job)
    out["engine"] = {"path": str(engine), "sha256": digest(engine.read_bytes())}
    # This executable's normal build tree resolves libneug.so from src/.
    library = engine.parents[2] / "src/libneug.so"
    if library.is_file():
        out["engine"]["library_sha256"] = digest(library.read_bytes())
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("candidates.json"))
    parser.add_argument("--engine", type=Path, help="installation override; normally auto-detected")
    args = parser.parse_args()
    try:
        if args.history.resolve() == args.output.resolve():
            raise ValueError("Output must not overwrite the input history")
        result = enumerate_history(args.history, find_engine(args.engine))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.output.parent,
                                         prefix=".candidates-", suffix=".json", delete=False) as handle:
            temp = Path(handle.name)
            json.dump(result, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        try:
            temp.replace(args.output)
        finally:
            temp.unlink(missing_ok=True)
        from render_hetionet_candidates import write_reports
        reports = write_reports(result, args.output)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        parser.exit(2, f"error: {exc}\n")
    print(f"{result['candidate_count']} candidates -> {args.output}")
    print(f"All-candidate statistics: {reports['statistics_markdown']}")
    print(f"Candidate list: {reports['markdown']}")
    print(f"Searchable page: {reports['html']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
