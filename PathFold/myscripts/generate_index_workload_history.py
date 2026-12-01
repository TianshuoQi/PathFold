#!/usr/bin/env python3
"""Generate reproducible, timestamped mixed BI arrivals for offline enumeration.

Every output row is a distinct synthetic arrival (count=1). This generator does
not execute queries or claim database throughput. It uses the SF1 training
parameter pool and supports time-varying template popularity and offered rates.
"""

import argparse
from bisect import bisect
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import random


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POOL = ROOT / "examples/cpp/query_templates/ldbc-bi/enumeration/parameters-sf1/parameters-train.jsonl"
DEFAULT_PROFILE = ROOT / "examples/cpp/query_templates/ldbc-bi/enumeration/high-load-profile.json"


def parameter_pool(path):
    pool = {}
    with Path(path).open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("phase", "performance") not in ("", "performance", "execution"):
                continue
            name = row.get("template_id") or row.get("query")
            params = row.get("parameters", {})
            if not isinstance(name, str) or not isinstance(params, dict):
                raise ValueError("Parameter pool needs template IDs and parameter objects")
            key = json.dumps(params, sort_keys=True, separators=(",", ":"), allow_nan=False)
            pool.setdefault(name, {})[key] = params
    if not pool:
        raise ValueError("Parameter pool contains no execution records")
    return {name: [params for _, params in sorted(values.items())]
            for name, values in sorted(pool.items())}


def positive_number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return value


def phases(profile, templates):
    configured = profile.get("phases", [])
    if not configured:
        raise ValueError("Profile must contain at least one phase")
    names = set()
    out = []
    for p in configured:
        name = p.get("name")
        if not isinstance(name, str) or not name or name in names:
            raise ValueError("Phase names must be distinct nonempty strings")
        names.add(name)
        fraction = positive_number(p.get("event_fraction"), "event_fraction")
        rate = positive_number(p.get("rate_multiplier", 1), "rate_multiplier")
        weight = positive_number(p.get("hot_weight", 1), "hot_weight")
        hot = p.get("hot_templates", [])
        if not isinstance(hot, list) or any(t not in templates for t in hot):
            raise ValueError(f"Unknown hot template in phase {name}")
        weights = [weight if t in hot else 1.0 for t in templates]
        cumulative, total = [], 0.0
        for w in weights:
            total += w
            cumulative.append(total)
        out.append({"name": name, "event_fraction": fraction,
                    "rate_multiplier": rate, "hot_templates": hot,
                    "hot_weight": weight, "cumulative": cumulative})
    if not math.isclose(sum(p["event_fraction"] for p in out), 1.0, abs_tol=1e-9):
        raise ValueError("Phase event_fraction values must sum to 1")
    return out


def generate(output, events=100000, rate=10000, seed=20261029,
             parameter_history=DEFAULT_POOL, profile_path=DEFAULT_PROFILE,
             start_time="2026-10-29T00:00:00Z"):
    if isinstance(events, bool) or not isinstance(events, int) or events < 1:
        raise ValueError("events must be a positive integer")
    positive_number(rate, "rate")
    pool = parameter_pool(parameter_history)
    templates = sorted(pool)
    profile = json.loads(Path(profile_path).read_text(encoding="utf-8"))
    schedule = phases(profile, templates)
    try:
        start = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
        if start.tzinfo is None or start.utcoffset() is None:
            raise ValueError("missing timezone")
        start = start.astimezone(timezone.utc)
    except (ValueError, AttributeError) as exc:
        raise ValueError("start_time needs an ISO-8601 timestamp with timezone") from exc
    # Interleave templates: short histories should not contain only the first
    # template when the parameter pool is large. Full coverage needs enough rows.
    coverage = [(name, pool[name][i]) for i in range(max(map(len, pool.values())))
                for name in templates if i < len(pool[name])]
    boundaries, fraction = [], 0.0
    for phase in schedule:
        fraction += phase["event_fraction"]
        boundaries.append(round(events * fraction))
    boundaries[-1] = events
    rng = random.Random(seed)
    counts, phase_counts, phase_details = Counter(), Counter(), {}
    observed_parameters = {name: set() for name in templates}
    elapsed = 0.0
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    first_stamp = last_stamp = None
    with output.open("w", encoding="utf-8") as handle:
        for i in range(events):
            phase = schedule[bisect(boundaries, i)]
            offered = rate * phase["rate_multiplier"]
            positive_number(offered, "phase offered rate")
            elapsed += rng.expovariate(offered)
            stamp = (start + timedelta(seconds=elapsed)).isoformat(timespec="microseconds").replace("+00:00", "Z")
            first_stamp = stamp if first_stamp is None else first_stamp
            last_stamp = stamp
            if i < len(coverage):
                name, params = coverage[i]
            else:
                name = templates[bisect(phase["cumulative"], rng.random() * phase["cumulative"][-1])]
                params = rng.choice(pool[name])
            row = {"execution_id": f"synthetic-{seed}-{i:09d}",
                   "template_id": name, "phase": "execution", "parameters": params,
                   "count": 1, "synthetic": True, "arrival_time": stamp,
                   "load_phase": phase["name"], "offered_qps": offered}
            text = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
            handle.write(text)
            digest.update(text.encode("utf-8"))
            counts[name] += 1
            observed_parameters[name].add(json.dumps(params, sort_keys=True, separators=(",", ":")))
            phase_counts[phase["name"]] += 1
            detail = phase_details.setdefault(phase["name"], {
                "first_arrival": stamp, "last_arrival": stamp, "offered_qps": offered,
                "template_counts": Counter()})
            detail["last_arrival"] = stamp
            detail["template_counts"][name] += 1
    summary = {"history_kind": "synthetic_timestamped_arrivals", "events": events,
               "base_offered_qps": rate, "seed": seed, "start_time": start.isoformat(),
               "first_arrival": first_stamp, "last_arrival": last_stamp,
               "simulated_duration_seconds": elapsed, "history_sha256": digest.hexdigest(),
               "parameter_history_sha256": hashlib.sha256(Path(parameter_history).read_bytes()).hexdigest(),
               "profile_sha256": hashlib.sha256(Path(profile_path).read_bytes()).hexdigest(),
               "template_counts": dict(sorted(counts.items())),
               "parameter_pool_counts": {name: len(pool[name]) for name in templates},
               "observed_parameter_counts": {name: len(observed_parameters[name]) for name in templates},
               "parameter_pool_coverage_complete": all(len(observed_parameters[name]) == len(pool[name]) for name in templates),
               "phase_counts": dict(phase_counts), "phase_details": phase_details,
               "coverage_prefix_records": min(events, len(coverage)),
               "arrival_process": "piecewise Poisson rate; phase fractions partition event count",
               "scope": "Offline synthetic arrivals, not executed queries or database throughput"}
    output.with_suffix(".metadata.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--events", type=int, default=100000)
    parser.add_argument("--rate", type=float, default=10000, help="base offered arrivals/second")
    parser.add_argument("--seed", type=int, default=20261029)
    parser.add_argument("--parameter-history", type=Path, default=DEFAULT_POOL)
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument("--start-time", default="2026-10-29T00:00:00Z")
    args = parser.parse_args()
    summary = generate(args.output, args.events, args.rate, args.seed,
                       args.parameter_history, args.profile, args.start_time)
    print(json.dumps({"output": str(args.output), "events": summary["events"],
                      "templates": len(summary["template_counts"]),
                      "simulated_duration_seconds": summary["simulated_duration_seconds"],
                      "history_sha256": summary["history_sha256"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
