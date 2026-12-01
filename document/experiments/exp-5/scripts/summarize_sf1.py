#!/usr/bin/env python3
"""Summarize fresh SF1 results with per-method reuse of identical query rewrites."""

import argparse
import json
import math
from pathlib import Path


def read(path):
    return json.loads(path.read_text())


def validated_queries(path):
    result = read(path)
    if result["status"] != "passed":
        raise ValueError(f"Query validation did not pass in {path}")
    return result["queries"]


def deployment_queries(root, identifier, configuration):
    build = root / "builds" / configuration["build"]
    if "validation_attempt" in configuration:
        attempt = configuration["validation_attempt"]
        return validated_queries(build / f"queries-{identifier}-{attempt}/validated.json")

    # Older fresh runs recorded the build identifier, but omitted the attempt.
    paths = build.glob(f"queries-{identifier}-*/validated.json")
    for path in sorted(paths, key=lambda p: int(p.parent.name.rsplit("-", 1)[1]), reverse=True):
        result = read(path)
        if result["status"] == "passed":
            return result["queries"]
    raise ValueError(f"No validated measurement for deployment {identifier}")


def summarize(root):
    baseline = validated_queries(root / "baseline/queries/validated.json")
    counts = {query: row["count"] for query, row in baseline.items()}
    request_count = sum(counts.values())
    if not counts or any(count <= 0 for count in counts.values()):
        raise ValueError("Baseline must contain positive query frequencies")
    base_ms = sum(counts[q] * row["median_ms"] for q, row in baseline.items()) / request_count
    deployments = read(root / "deployment-texts.json")
    expected = {
        f"{budget}/{method}": identifier
        for identifier, deployment in deployments.items()
        for budget, method in deployment["cases"]
    }
    cases, configurations = {}, {}
    for path in sorted((root / "shards").glob("*.json")):
        shard = read(path)
        cases.update(shard["budgets"])
        configurations.update(shard["configurations"])
    if not expected:
        raise ValueError("No deployment cases")
    if missing := expected.keys() - cases.keys():
        raise ValueError(f"Missing measured cases: {', '.join(sorted(missing))}")
    if cases != expected:
        raise ValueError("Measured cases differ from the deployment plan")

    measured = {
        identifier: deployment_queries(root, identifier, configurations[identifier])
        for identifier in set(cases.values())
    }
    seen, rows = {}, {}
    order = sorted(cases, key=lambda case: int(case.split("/")[0]))
    for case in order:
        budget, method = case.split("/")
        identifier = cases[case]
        configuration = configurations[identifier]
        timings = measured[identifier]
        texts = deployments[identifier]["texts"]
        if counts.keys() != timings.keys() or counts.keys() != texts.keys():
            raise ValueError(f"Query coverage differs from the baseline for {case}")
        raw_total, reuse_total, fresh = 0.0, 0.0, 0
        for query, count in counts.items():
            row = timings[query]
            median = row["median_ms"]
            if row["count"] != count or not math.isfinite(median) or median < 0:
                raise ValueError(f"Invalid timing or query frequency for {case}/{query}")
            raw_total += count * median
            mode, cypher = texts[query]
            if mode == "original":
                reused = baseline[query]["median_ms"]
            else:
                key = (method, query, cypher)
                fresh += key not in seen
                reused = seen.setdefault(key, median)
            reuse_total += count * reused
        reuse_ms = reuse_total / request_count
        rows[case] = dict(
            budget_bytes=int(budget), method=method, reuse_ms=reuse_ms,
            raw_ms=raw_total / request_count, speedup=base_ms / reuse_ms if reuse_ms else None,
            fresh=fresh, indexes=len(configuration["selected"]),
            actual_mb=configuration["actual_storage_bytes"] / 1_000_000,
            rewritten=configuration["selected_plan_queries"],
        )
    return dict(base_ms=base_ms, counts=counts, rows=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path, help="Completed output of run_sf1_lab.sh")
    args = parser.parse_args()
    try:
        result = summarize(args.run_directory)
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
