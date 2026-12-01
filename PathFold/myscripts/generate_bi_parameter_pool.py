#!/usr/bin/env python3
"""Build diverse BI parameter combinations from read-only SF1 domain queries.

This creates synthetic parameters, not an official LDBC parameter distribution
or a record of executed business queries. Domain support is not proof that a
complete BI query returns a nonempty result. Train and holdout combinations are
disjoint; individual parameter values may intentionally overlap.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import random
import subprocess

try:
    from .enumerate_bi_history import instantiate_query, cypher_tokens
except ImportError:
    from enumerate_bi_history import instantiate_query, cypher_tokens


ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "examples/cpp/query_templates/ldbc-bi/enumeration"
DEFAULT_MANIFEST = BASE / "manifest-with-provenance.json"
DOMAIN_QUERIES = {
    "tags": "MATCH (m:COMMENT:POST)-[:HASTAG]->(t:TAG) RETURN t.name AS name,count(*) AS support ORDER BY support DESC,name",
    "interest_tags": "MATCH (p:PERSON)-[:HASINTEREST]->(t:TAG) RETURN t.name AS name,count(*) AS support ORDER BY support DESC,name",
    "tag_classes": "MATCH (m:COMMENT:POST)-[:HASTAG]->(:TAG)-[:HASTYPE]->(t:TAGCLASS) RETURN t.name AS name,count(*) AS support ORDER BY support DESC,name",
    "people": "MATCH (p:PERSON)-[:ISLOCATEDIN]->(city:PLACE)-[:ISPARTOF]->(country:PLACE) RETURN p.id,city.id,country.name ORDER BY p.id",
    "companies": "MATCH (p:PERSON)-[:WORKAT]->(o:ORGANISATION) RETURN o.name AS name,count(*) AS support ORDER BY support DESC,name",
    "languages": "MATCH (p:POST) WHERE p.language IS NOT NULL AND p.language <> '' RETURN p.language AS name,count(*) AS support ORDER BY support DESC,name",
    "lengths": "MATCH (m:COMMENT:POST) WHERE m.length > 0 RETURN m.length AS length,count(*) AS support ORDER BY length",
    "message_dates": "MATCH (m:COMMENT:POST) RETURN min(m.creationDate),max(m.creationDate)",
    "post_dates": "MATCH (m:POST) RETURN min(m.creationDate),max(m.creationDate)",
    "forum_dates": "MATCH (m:FORUM) RETURN min(m.creationDate),max(m.creationDate)",
    "person_dates": "MATCH (m:PERSON) RETURN min(m.creationDate),max(m.creationDate)",
    "knows_dates": "MATCH (:PERSON)-[k:KNOWS]->(:PERSON) RETURN min(k.creationDate),max(k.creationDate)",
    "country_pairs": "MATCH (a:PERSON)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(ca:PLACE), (a)-[:KNOWS]->(b:PERSON)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(cb:PLACE) WHERE ca.name <> cb.name RETURN ca.name,cb.name,count(*) AS support ORDER BY support DESC,ca.name,cb.name",
    "country_classes": "MATCH (p:PERSON)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country:PLACE), (p)<-[:HASCREATOR]-(:COMMENT:POST)-[:HASTAG]->(:TAG)-[:HASTYPE]->(tc:TAGCLASS) RETURN country.name,tc.name,count(*) AS support ORDER BY support DESC,country.name,tc.name",
}


def signature(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def extract_domains(database, runner, artifacts):
    """The runner opens the database READ_ONLY when commands are absent."""
    artifacts.mkdir(parents=True, exist_ok=True)
    job = {"database": str(database.resolve()), "warmup": 0, "runs": 1, "max_rows": 100000,
           "queries": [{"id": name, "cypher": query, "export_rows": True}
                       for name, query in DOMAIN_QUERIES.items()]}
    ip, op = artifacts / "domains-input.json", artifacts / "domains-output.json"
    write_json(ip, job)
    with (artifacts / "domains.log").open("w") as log:
        subprocess.run([str(runner.resolve()), str(ip), str(op)], stdout=log,
                       stderr=subprocess.STDOUT, check=True, timeout=300)
    raw = json.loads(op.read_text())
    if not raw.get("complete"):
        raise ValueError("Incomplete domain extraction")
    domains = {}
    for result in raw["queries"]:
        if not result.get("ok") or not result.get("rows"):
            raise ValueError(f"Domain query failed or empty: {result['id']}: {result.get('error')}")
        domains[result["id"]] = result["rows"]
    snapshot = {"kind": "sf1_read_only_parameter_domains", "domains": domains,
                "database": str(database.resolve()), "queries": DOMAIN_QUERIES,
                "runner_sha256": sha(runner), "raw_output_sha256": sha(op),
                "timestamp_unit": "milliseconds since Unix epoch (runner wire format)",
                "scope": "Observed domain support; complete business queries have not been executed"}
    write_json(artifacts / "domains.json", snapshot)
    return snapshot


def spread(values, count, rng):
    """Pick across the full ordered domain, including hot and cold ranks."""
    if not values:
        raise ValueError("Cannot sample an empty domain")
    if len(values) >= count:
        return [values[rng.randrange(i * len(values) // count,
                                    (i + 1) * len(values) // count)] for i in range(count)]
    result = []
    while len(result) < count:
        cycle = list(values)
        rng.shuffle(cycle)
        result.extend(cycle)
    return result[:count]


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def date_samples(domain, count, rng, reserve_days=0):
    low, high = domain[0]
    low, high = int(low // 1000) + 1, int(high // 1000) - reserve_days * 86400 - 1
    if high - low < count:
        raise ValueError("Observed date range is too small for distinct samples/windows")
    # One draw per stratum guarantees distinct instants without inventing dates
    # outside the observed support. Window lengths use seconds, not month math.
    return [rng.randrange(low + i * (high - low) // count,
                          low + (i + 1) * (high - low) // count) for i in range(count)]


def combinations(domains, count, seed):
    required = set(DOMAIN_QUERIES)
    if required - domains.keys():
        raise ValueError(f"Missing domains: {sorted(required - domains.keys())}")
    rows = {}
    names = [f"bi{i}" for i in range(1, 21)]
    names = [name + "a" if name in ("bi14", "bi15", "bi19") else name for name in names]
    people = sorted({tuple(row) for row in domains["people"]})
    cities = sorted({row[1] for row in people})
    countries = sorted({row[2] for row in people})
    if len({row[0] for row in people}) < 2 or len(cities) < 2 or len({r[0] for r in domains["tags"]}) < 2:
        raise ValueError("Need at least two distinct people, cities and tags")
    people_by_country = {country: [p[0] for p in people if p[2] == country] for country in countries}
    for name in names:
        rng = random.Random(f"{seed}:{name}")
        tags = spread(domains["interest_tags" if name == "bi18" else "tags"], count, rng)
        if name in ("bi5", "bi6", "bi7", "bi18") and len({r[0] for r in tags}) < count:
            raise ValueError(f"{name} needs at least {count} distinct active tags")
        cc = spread(domains["country_classes"], count, rng)
        cps = spread(domains["country_pairs"], count, rng)
        tc = spread(domains["tag_classes"], count, rng)
        ps = spread(people, count, rng)
        cs = spread(countries, count, rng)
        companies = spread(domains["companies"], count, rng)
        lengths = spread(domains["lengths"], count, rng)
        language_names = [row[0] for row in domains["languages"]]
        domain_name = {"bi4": "forum_dates", "bi9": "post_dates", "bi11": "knows_dates",
                       "bi13": "person_dates"}.get(name, "message_dates")
        dates = date_samples(domains[domain_name], count, rng,
                             200 if name == "bi2" else 365 if name in ("bi8", "bi9", "bi11", "bi16") else 0)
        city_pairs = []
        if name == "bi19a":
            capacity = len(cities) * (len(cities) - 1)
            if capacity < count:
                raise ValueError(f"Need at least {count} distinct ordered city pairs")
            # Sample the pair space without constructing an O(cities^2) list
            # or failing randomly because two independent draws duplicated.
            for rank in rng.sample(range(capacity), count):
                first, second = divmod(rank, len(cities) - 1)
                if second >= first:
                    second += 1
                city_pairs.append((cities[first], cities[second]))
        result = []
        for i in range(count):
            day = dates[i]
            window = (7, 30, 90, 180, 365)[i % 5]
            start_end = {"startDate": timestamp(day), "endDate": timestamp(day + window * 86400)}
            if name in ("bi1", "bi4"):
                params = {"date": timestamp(day)}
            elif name == "bi2":
                params = {"tagClass": tc[i][0], "startDate": timestamp(day)}
            elif name == "bi3":
                params = {"country": cc[i][0], "tagClass": cc[i][1]}
            elif name in ("bi5", "bi6", "bi7", "bi18"):
                params = {"tag": tags[i][0]}
            elif name == "bi8":
                params = {"tag": tags[i][0], **start_end}
            elif name == "bi9":
                params = start_end
            elif name == "bi10":
                upper = (2, 3, 4)[i % 3]
                params = {"personId": rng.choice(people_by_country[cc[i][0]]),
                          "country": cc[i][0], "tagClass": cc[i][1],
                          "minPathDistance": 1 + i % 2, "maxPathDistance": upper}
            elif name == "bi11":
                params = {"country": cs[i], **start_end}
            elif name == "bi12":
                params = {"lengthThreshold": lengths[i][0] + 1, "startDate": timestamp(day),
                          "languages": sorted(rng.sample(language_names, min(1 + i % 3, len(language_names))))}
            elif name == "bi13":
                params = {"country": cs[i], "endDate": timestamp(day)}
            elif name == "bi14a":
                params = {"country1": cps[i][0], "country2": cps[i][1]}
            elif name == "bi15a":
                other = rng.choice(people)[0]
                while other == ps[i][0]:
                    other = rng.choice(people)[0]
                params = {"person1Id": ps[i][0], "person2Id": other}
            elif name == "bi16":
                other = rng.choice(domains["tags"])[0]
                while other == tags[i][0]:
                    other = rng.choice(domains["tags"])[0]
                half = (7, 30, 90)[i % 3] * 86400
                params = {"tagA": tags[i][0], "tagB": other, "dateA": timestamp(day),
                          "dateAEnd": timestamp(day + half), "dateB": timestamp(day + half),
                          "dateBEnd": timestamp(day + 2 * half), "maxKnowsLimit": (5, 10, 20, 50, 100)[i % 5]}
            elif name == "bi17":
                params = {"tag": tags[i][0], "delta": (1, 6, 12, 24, 48, 72, 168)[i % 7]}
            elif name == "bi19a":
                first, second = city_pairs[i]
                params = {"city1Id": first, "city2Id": second}
            else:
                params = {"company": companies[i][0], "person2Id": ps[i][0]}
            result.append(params)
        if len({signature(p) for p in result}) != count:
            raise ValueError(f"Insufficient distinct combinations for {name}; refusing duplicate padding")
        rng.shuffle(result)
        rows[name] = result
    return rows


def generate(snapshot, output, train_count=128, holdout_count=32, seed=20261030,
             manifest_path=DEFAULT_MANIFEST):
    if any(isinstance(n, bool) or not isinstance(n, int) or n < 1 for n in (train_count, holdout_count)):
        raise ValueError("Train and holdout counts must be positive integers")
    domains = snapshot["domains"]
    if len(domains.get("people", [])) < 2:
        raise ValueError("Need at least two people")
    pools = combinations(domains, train_count + holdout_count, seed)
    manifest = json.loads(manifest_path.read_text())
    root = (manifest_path.parent / manifest.get("root", ".")).resolve()
    if set(pools) != set(manifest["templates"]):
        raise ValueError("Pool templates and manifest templates differ")
    split_rows = {"train": [], "holdout": []}
    stats = {}
    for name, values in pools.items():
        spec = manifest["templates"][name]
        source_path = root / spec["file"]
        if sha(source_path) != spec["sha256"]:
            raise ValueError(f"Source provenance changed: {name}")
        source = source_path.read_text()
        text_signatures = set()
        for i, params in enumerate(values):
            expected = set(spec.get("parameter_types", {})) | set(spec.get("structural_parameters", []))
            if set(params) != expected:
                raise ValueError(f"Unexpected parameter keys for {name}")
            cypher, _ = instantiate_query(source, spec, params, name, specialize=True)
            if any(kind == "parameter" for kind, token in cypher_tokens(cypher)):
                raise ValueError(f"Unbound runtime parameter: {name}")
            text_signatures.add(cypher)
            split = "train" if i < train_count else "holdout"
            split_rows[split].append({"execution_id": f"sf1-pool-{seed}-{name}-{i:04d}",
                                     "template_id": name, "phase": "execution", "parameters": params,
                                     "count": 1, "synthetic": True, "parameter_split": split})
        if len(text_signatures) != len(values):
            raise ValueError(f"Distinct parameter objects collapse to identical queries: {name}")
        stats[name] = {"train": train_count, "holdout": holdout_count, "total": len(values),
                       "distinct_specialized_queries": len(text_signatures),
                       "distinct_values": {key: len({signature(p[key]) for p in values}) for key in sorted(values[0])}}
    output.mkdir(parents=True, exist_ok=True)
    files = {}
    for split, records in split_rows.items():
        path = output / f"parameters-{split}.jsonl"
        path.write_text("".join(signature(row) + "\n" for row in records))
        files[split] = {"file": path.name, "rows": len(records), "sha256": sha(path)}
    summary = {"kind": "synthetic_bi_parameters_from_observed_domains", "seed": seed,
               "database": snapshot.get("database"), "manifest_sha256": sha(manifest_path),
               "domain_snapshot_sha256": hashlib.sha256(signature(snapshot).encode()).hexdigest(),
               "domain_sizes": {key: len(value) for key, value in domains.items()},
               "files": files, "templates": stats,
               "sampling": "Stratified active-domain ranks, multiple time windows and structural path bounds; seeded random split",
               "holdout": "Disjoint complete parameter combinations; individual values can overlap; do not use holdout for selection",
               "scope": "All combinations instantiate to distinct typed Cypher; complete-query result nonemptiness and latency are unverified",
               "producer_requirements": "BI15a/19a/20 still need their declared weight computations for real execution"}
    write_json(output / "metadata.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--database", type=Path)
    group.add_argument("--domain-snapshot", type=Path)
    parser.add_argument("--runner", type=Path, default=ROOT / "build/examples/cpp/benchmark_index_queries")
    parser.add_argument("--artifacts", type=Path, default=ROOT / "logs/bi-parameter-domains")
    parser.add_argument("--output", type=Path, default=BASE / "parameters-sf1")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--train-count", type=int, default=128)
    parser.add_argument("--holdout-count", type=int, default=32)
    parser.add_argument("--seed", type=int, default=20261030)
    args = parser.parse_args()
    snapshot = (json.loads(args.domain_snapshot.read_text()) if args.domain_snapshot
                else extract_domains(args.database, args.runner, args.artifacts))
    summary = generate(snapshot, args.output, args.train_count, args.holdout_count, args.seed, args.manifest)
    print(json.dumps({"output": str(args.output), "templates": len(summary["templates"]), "files": summary["files"]}, indent=2))


if __name__ == "__main__":
    main()
