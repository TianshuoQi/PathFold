"""Build an explicit, fully literal LDBC BI workload without opening a database.

Templates and parameter pools are construction inputs only.  Every output owner
is one complete Cypher string; its frequency is the sum of repeated requests for
that exact string.  This is deliberately not the enumerator's execution-only
``specialize_parameters`` mode.  The output manifest describes new ordinary
business queries with no runtime parameters.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from myscripts.enumerate_bi_history import (
    cypher_tokens,
    history_rows,
    normalized_type,
    parameter_name,
    parameter_value,
    typed_literal,
)
from selection.engine_root import engine_root


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = engine_root() / "examples/cpp/query_templates/ldbc-bi/enumeration/manifest-with-provenance.json"
DEFAULT_POOL = DEFAULT_MANIFEST.parent / "parameters-sf1/parameters-train.jsonl"
COUNTRY_TEMPLATES = frozenset({"bi3", "bi10", "bi11", "bi13"})
EXCLUDED_FAMILIES = frozenset({14, 15})
BI19_SOURCE_SHA = "7f7251c9c174407420cde61ad49085fabe7fa710559172d9e39b331610c9fe38"


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def sha256(value: str | bytes) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def family_number(identity: str) -> int | None:
    """Recognize the whole numeric family, including aliases and suffix variants."""
    match = re.match(r"^(?:bi[-_]?)?([0-9]+)(?=$|[^0-9])", identity.lower())
    return int(match.group(1)) if match else None


def excluded(identity: str) -> bool:
    return family_number(identity) in EXCLUDED_FAMILIES


def positive_integer(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def allocate(total: int, weights: list[tuple[str, Fraction]]) -> dict[str, int]:
    """Largest remainder; input order is the explicit, deterministic tie break."""
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise ValueError("Allocation total must be a nonnegative integer")
    if not weights or len({key for key, _ in weights}) != len(weights):
        raise ValueError("Allocation keys must be nonempty and unique")
    denominator = sum((weight for _, weight in weights), Fraction())
    if denominator <= 0 or any(weight <= 0 for _, weight in weights):
        raise ValueError("Allocation weights must be positive")
    exact = [total * weight / denominator for _, weight in weights]
    counts = [value.numerator // value.denominator for value in exact]
    order = sorted(range(len(weights)), key=lambda i: (-(exact[i] - counts[i]), i))
    for i in order[:total - sum(counts)]:
        counts[i] += 1
    return {key: counts[i] for i, (key, _) in enumerate(weights)}


def _significant(text: str) -> list[tuple[str, str]]:
    # Comments remain barriers: a placeholder never reaches across a comment.
    return [(kind, token) for kind, token in cypher_tokens(text) if kind != "space"]


def _replace_declared_placeholder(text: str, old: str, replacement: str,
                                  count: int) -> str:
    positive_integer(count, "Substitution count")
    pattern = _significant(old)
    if not pattern or any(kind == "comment" for kind, _ in pattern):
        raise ValueError("A declared placeholder cannot contain comments")
    tokens = []
    offset = 0
    for kind, token in cypher_tokens(text):
        if kind != "space":
            tokens.append((kind, token, offset, offset + len(token)))
        offset += len(token)
    matches = []
    i = 0
    while i <= len(tokens) - len(pattern):
        if [(kind, token) for kind, token, _, _ in tokens[i:i + len(pattern)]] == pattern:
            matches.append((tokens[i][2], tokens[i + len(pattern) - 1][3]))
            i += len(pattern)
        else:
            i += 1
    if len(matches) < count:
        raise ValueError(f"Declared placeholder has only {len(matches)} occurrences, expected {count}: {old!r}")
    for start, end in reversed(matches[:count]):
        text = text[:start] + replacement + text[end:]
    return text


def assert_fully_literal(query: str, *, legacy_placeholders: bool = True) -> None:
    tokens = _significant(query)
    if any(kind == "parameter" for kind, _ in tokens):
        raise ValueError("Fully literal query contains a runtime parameter token")
    if legacy_placeholders:
        for i, (kind, token) in enumerate(tokens):
            if kind == "quoted" and token[0] != "`" and "{}" in token:
                raise ValueError("Unresolved quoted template placeholder")
            if (kind, token) == ("symbol", "{") and i + 1 < len(tokens) and tokens[i + 1] == ("symbol", "}"):
                raise ValueError("Unresolved unquoted template placeholder")


def instantiate_literal(source: str, spec: dict, parameters: dict) -> tuple[str, dict]:
    """Bind declared placeholders and actual parameter tokens, never raw substrings.

    Placeholder processing happens before inserting values, so a value containing
    ``{}``, ``$country`` or Cypher punctuation remains ordinary data.
    """
    types = spec.get("parameter_types", {})
    structural = set(spec.get("structural_parameters", []))
    expected = set(types) | structural
    if not isinstance(parameters, dict) or set(parameters) != expected:
        raise ValueError(f"Parameter names differ: expected {sorted(expected)}")
    if structural.intersection(types):
        raise ValueError("Structural and scalar parameter declarations overlap")
    values, literals = {}, {}
    for name, kind in types.items():
        value = parameter_value(spec, name, parameters[name])
        literal = typed_literal(value, kind)
        literals[name] = literal
        values[name] = {"type": normalized_type(kind), "value": value,
                        "pool_value": parameters[name], "literal": literal}
    for name in structural:
        value = parameters[name]
        if isinstance(value, bool) or not isinstance(value, (int, str)) or not re.fullmatch(r"[0-9]+", str(value)):
            raise ValueError(f"Structural path bound must be a nonnegative integer: {name}")
        typed_literal(value, "INT64")
        literals[name] = str(int(value))
        values[name] = {"type": "INT64", "value": int(value), "pool_value": value,
                        "literal": literals[name], "structural": True}
    query = source
    for substitution in spec.get("substitutions", []):
        name = substitution["parameter"]
        if name not in expected or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"Undeclared or invalid placeholder parameter: {name}")
        query = _replace_declared_placeholder(query, substitution["text"], "$" + name,
                                              substitution.get("count", 1))
    # Check leftovers before values are inserted, but named parameters are still
    # expected at this point.  This also catches a stale substitution count.
    skeleton = "".join("0" if kind == "parameter" else text
                       for kind, text in cypher_tokens(query))
    assert_fully_literal(skeleton)
    rendered, seen = [], set()
    for kind, token in cypher_tokens(query):
        if kind == "parameter":
            name = parameter_name(token)
            if name not in literals:
                raise ValueError(f"Undeclared runtime parameter: {name}")
            seen.add(name)
            token = literals[name]
        rendered.append(token)
    if seen != expected:
        raise ValueError(f"Declared parameters are not used: {sorted(expected - seen)}")
    query = "".join(rendered)
    assert_fully_literal(query, legacy_placeholders=False)
    return query, values


def corrected_spec(template: str, source: str, spec: dict) -> tuple[dict, dict | None]:
    """Correct one pinned, demonstrably reversed legacy city placeholder mapping."""
    fixed = deepcopy(spec)
    old = [{"text": "{}", "parameter": "city1Id", "count": 1},
           {"text": "{}", "parameter": "city2Id", "count": 1}]
    if template != "bi19a" or spec.get("substitutions") != old:
        return fixed, None
    if sha256(source) != BI19_SOURCE_SHA:
        raise ValueError("Unknown BI19 source with the reversed legacy city mapping; review before use")
    fixed["substitutions"] = [dict(old[1]), dict(old[0])]
    correction = {"template": template, "source_sha256": sha256(source),
                  "original_substitutions": old,
                  "corrected_substitutions": fixed["substitutions"],
                  "reason": "Source first binds city2 and then city1; bind city2Id and city1Id to their named roles.",
                  "original_manifest_modified": False}
    return fixed, correction


def aggregate_requests(records: list[dict]) -> list[dict]:
    """The sole workload identity is exact complete Cypher text, not a template."""
    owners: dict[str, dict] = {}
    record_ids = set()
    for record in records:
        if record["id"] in record_ids:
            raise ValueError("Duplicate request-record ID")
        record_ids.add(record["id"])
        count = positive_integer(record["count"], "Request count")
        query = record["cypher"]
        assert_fully_literal(query, legacy_placeholders=False)
        qid = "Q-" + sha256(query)
        pipeline = record.get("online_pipeline")
        sources = record.get("computation_sources", [])
        if qid not in owners:
            owners[qid] = {"id": qid, "cypher": query, "sql_sha256": sha256(query),
                           "count": 0, "record_ids": [], "lineage_ids": [],
                           "computation_sources": sources, "online_pipeline": pipeline}
        owner = owners[qid]
        if owner["cypher"] != query or owner["online_pipeline"] != pipeline or owner["computation_sources"] != sources:
            raise ValueError("The same consumer SQL has incompatible producer provenance")
        owner["count"] += count
        owner["record_ids"].append(record["id"])
        if record["lineage_id"] not in owner["lineage_ids"]:
            owner["lineage_ids"].append(record["lineage_id"])
    return [owners[key] for key in sorted(owners)]


def _checked_text(root: Path, spec: dict, provenance: dict) -> str:
    path = (root / spec["file"]).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f"Template source escapes its declared root: {path}")
    data = path.read_bytes()
    actual = sha256(data)
    if spec.get("sha256") != actual:
        raise ValueError(f"Source hash mismatch: {path}")
    provenance[str(path)] = actual
    return data.decode("utf-8")


def design_history(manifest_path: Path = DEFAULT_MANIFEST, parameter_pool: Path = DEFAULT_POOL,
                   *, requests: int = 100000, contexts_per_variant: int = 2,
                   control_countries: list[str] | None = None,
                   parameter_pool_dataset: str = "SF1",
                   include_all_families: bool = False) -> dict:
    """Pure file-to-file history design.  No timing fields affect any choice."""
    positive_integer(requests, "requests")
    positive_integer(contexts_per_variant, "contexts_per_variant")
    manifest_path, parameter_pool = Path(manifest_path).resolve(), Path(parameter_pool).resolve()
    manifest = json.loads(manifest_path.read_text())
    root = (manifest_path.parent / manifest.get("root", ".")).resolve()
    source_hashes = {str(manifest_path): sha256(manifest_path.read_bytes()),
                     str(parameter_pool): sha256(parameter_pool.read_bytes())}
    excluded_families = frozenset() if include_all_families else EXCLUDED_FAMILIES
    def is_excluded(name):
        return family_number(name) in excluded_families
    templates = {name: spec for name, spec in manifest["templates"].items() if not is_excluded(name)}
    names = sorted(templates, key=lambda name: (family_number(name) or 10**9, name))
    if not names:
        raise ValueError("No eligible templates")
    aliases = manifest.get("aliases", {})
    pools: dict[str, list[dict]] = {name: [] for name in names}
    skipped, pool_ids = {}, {}
    for row in history_rows(parameter_pool):
        identity = row.get("template_id", row.get("query", ""))
        template = aliases.get(identity, identity)
        if is_excluded(identity) or is_excluded(template):
            skipped[template] = skipped.get(template, 0) + 1
            continue
        if template not in templates:
            raise ValueError(f"Unknown parameter-pool template: {identity}")
        if row.get("phase", "execution") != "execution":
            continue
        parameters = row.get("parameters", {})
        if isinstance(parameters, str):
            parameters = json.loads(parameters)
        key = canonical(parameters)
        identity = str(row.get("execution_id", row.get("id", "parameters-" + sha256(key))))
        previous = pool_ids.setdefault(identity, (template, key))
        if previous != (template, key):
            raise ValueError(f"One pool ID describes different values: {identity}")
        pools[template].append({"id": identity, "parameters": parameters})
    if any(not pools[name] for name in names):
        raise ValueError("Every retained template needs a parameter pool")
    country_templates = sorted(COUNTRY_TEMPLATES.intersection(templates))
    if country_templates:
        countries = set.intersection(*[{row["parameters"]["country"] for row in pools[name]}
                                       for name in country_templates])
        if "China" not in countries:
            raise ValueError("China must be present in each country template's source pool")
        controls = sorted(countries - {"China"})[:2] if control_countries is None else list(control_countries)
        if len(controls) != 2 or len(set(controls)) != 2 or "China" in controls or not set(controls) <= countries:
            raise ValueError("Specify two distinct non-China controls present in every country pool")
    else:
        controls = []
    output_files, new_sources, pipelines = {}, {}, {}
    registry = manifest.get("computation_sources", {})
    active = set()

    def source_entry(name: str) -> None:
        if name in new_sources:
            return
        if is_excluded(name) or name not in registry or name in active:
            raise ValueError(f"Invalid, excluded or cyclic computation source: {name}")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", name):
            raise ValueError("Invalid computation source identity")
        active.add(name)
        spec = registry[name]
        if spec.get("parameter_types") or spec.get("substitutions") or spec.get("structural_parameters"):
            raise ValueError("Parameterized computation producers need explicit per-query literal construction")
        for dependency in spec.get("depends_on", []):
            source_entry(dependency)
        source = _checked_text(root, spec, source_hashes)
        assert_fully_literal(source)
        original = spec.get("provenance")
        if not original:
            raise ValueError(f"Missing original online producer provenance: {name}")
        original_source = _checked_text(root, original, source_hashes)
        assert_fully_literal(original_source)
        if not any(kind == "word" and token.upper() == "SET" for kind, token in cypher_tokens(original_source)):
            raise ValueError(f"Expected the original online SET producer: {name}")
        cloned = deepcopy(spec)
        cloned["file"] = f"computation-sources/{name}.cypher"
        cloned["provenance"]["original_file"] = str((root / original["file"]).resolve())
        cloned["provenance"]["file"] = f"original-producers/{name}.cypher"
        output_files[cloned["file"]] = source
        output_files[cloned["provenance"]["file"]] = original_source
        new_sources[name] = cloned
        pipelines[name] = {"id": name, "role": "online_update_producer", "cypher": original_source,
                           "sha256": sha256(original_source), "original_file": str((root / original["file"]).resolve()),
                           "depends_on": list(spec.get("depends_on", [])),
                           "writes": deepcopy(spec.get("catalog_projections", [])),
                           "parameter_types": {}, "parameters": {},
                           "candidate_readonly_normalization": {"file": cloned["file"], "sha256": sha256(source),
                                                                "not_the_complete_online_request": True},
                           "required_constraints": deepcopy(spec.get("required_constraints", {}))}
        active.remove(name)

    for name in names:
        for entry in templates[name].get("computation_sources", []):
            source_entry(entry)

    template_counts = allocate(requests, [(name, Fraction(1)) for name in names])
    records, lineage, profiles, corrections = [], {}, [], []
    for template in names:
        source = _checked_text(root, templates[template], source_hashes)
        output_files[f"original-templates/{template}.cypher"] = source
        spec, correction = corrected_spec(template, source, templates[template])
        if correction:
            corrections.append(correction)
        fixed_country = template in COUNTRY_TEMPLATES
        structural = sorted(spec.get("structural_parameters", []))
        groups: dict[str, dict] = {}
        # Validate all pool rows and rank by source ID; this does not consult
        # count/latency fields or discard the co-occurrence of residual values.
        for row in sorted(pools[template], key=lambda r: (r["id"], canonical(r["parameters"]))):
            _, typed = instantiate_literal(source, spec, row["parameters"])
            structure = {key: typed[key]["value"] for key in structural}
            group_key = canonical(structure)
            remaining = {key: value["literal"] for key, value in typed.items()
                         if key not in structural and not (fixed_country and key == "country")}
            group = groups.setdefault(group_key, {"structure": structure, "contexts": {}})
            group["contexts"].setdefault(canonical(remaining), row)
        country_weights = ([("China", Fraction(70)), (controls[0], Fraction(15)), (controls[1], Fraction(15))]
                           if fixed_country else [("__unchanged__", Fraction(1))])
        country_counts = allocate(template_counts[template], country_weights)
        for country, _ in country_weights:
            structural_counts = allocate(country_counts[country], [(key, Fraction(1)) for key in sorted(groups)])
            for key in sorted(groups):
                group = groups[key]
                contexts = sorted(group["contexts"].values(), key=lambda r: (r["id"], canonical(r["parameters"])))[:contexts_per_variant]
                context_counts = allocate(structural_counts[key], [(str(i), Fraction(1)) for i in range(len(contexts))])
                for number, context in enumerate(contexts):
                    count = context_counts[str(number)]
                    if not count:
                        continue
                    parameters = deepcopy(context["parameters"])
                    if fixed_country:
                        parameters["country"] = country
                    query, typed = instantiate_literal(source, spec, parameters)
                    query_id = "Q-" + sha256(query)
                    lineage_id = "L-" + sha256(canonical([template, parameters, context["id"]]))
                    entries = list(spec.get("computation_sources", []))
                    order, seen = [], set()

                    def append_producer(entry: str) -> None:
                        if entry in seen:
                            return
                        for dependency in pipelines[entry]["depends_on"]:
                            append_producer(dependency)
                        seen.add(entry)
                        order.append(deepcopy(pipelines[entry]))

                    for entry in entries:
                        append_producer(entry)
                    pipeline = None
                    if order:
                        pipeline = {"execution_order": order + [{"role": "consumer", "cypher": query,
                                                                 "sha256": sha256(query), "parameter_types": {}, "parameters": {}}],
                                    "full_request_requires_online_updates": True,
                                    "cost_status": "requires_complete_pipeline_pricing",
                                    "producers_are_not_additional_workload_arrivals": True}
                    lineage[lineage_id] = {"id": lineage_id, "query_id": query_id,
                                           "prototype": template, "family": "bi" + str(family_number(template)),
                                           "source_file": str((root / templates[template]["file"]).resolve()),
                                           "source_sha256": sha256(source), "pool_record_id": context["id"],
                                           "pool_parameters": context["parameters"], "parameter_values": parameters,
                                           "typed_parameters": typed, "structural_values": group["structure"],
                                           "country_override": country if fixed_country else None,
                                           "count": count, "sql_sha256": sha256(query), "mapping_correction": correction}
                    profiles.append({"prototype": template, "country": country if fixed_country else None,
                                     "structural_values": group["structure"], "pool_record_id": context["id"],
                                     "query_id": query_id, "lineage_id": lineage_id, "count": count})
                    # Repeated event records deliberately demonstrate exact SQL
                    # aggregation; counts remain the genuine designed frequency.
                    parts = [count] if count == 1 else [count // 2, count - count // 2]
                    for part, amount in enumerate(parts):
                        records.append({"id": lineage_id + f"-event-{part}", "cypher": query,
                                        "count": amount, "lineage_id": lineage_id,
                                        "computation_sources": entries, "online_pipeline": pipeline})
    owners = aggregate_requests(records)
    if sum(owner["count"] for owner in owners) != requests:
        raise ValueError("History aggregation changed the request mass")
    new_manifest = {"root": ".", "templates": {}, "aliases": {}, "computation_sources": new_sources}
    history, queries = [], []
    for owner in owners:
        qid, count = owner["id"], owner["count"]
        path = f"queries/{qid}.cypher"
        output_files[path] = owner["cypher"]
        new_manifest["templates"][qid] = {"file": path, "sha256": owner["sql_sha256"],
                                          "parameter_types": {}, "parameter_units": {}, "substitutions": [],
                                          "structural_parameters": [], "computation_sources": owner["computation_sources"]}
        execution = {"id": "execution-" + owner["sql_sha256"], "template": qid, "parameters": {}, "count": count}
        history.append({"execution_id": execution["id"], "template_id": qid, "parameters": {}, "count": count,
                        "phase": "execution", "synthetic": True})
        queries.append({**owner, "role": "workload", "frequency": count / requests,
                        "frequency_exact": str(Fraction(count, requests)), "parameter_mode": "shared",
                        "parameter_types": {}, "parameter_units": {}, "parameter_spec": {},
                        "structural_parameters": [], "executions": [execution]})
    profile = {"format_version": 1, "requests": requests, "history_kind": "synthetic_complete_literal_queries",
               "selector_input_contract": "One exact complete Cypher Q and its frequency f; no runtime parameters or template-level plan averaging.",
               "excluded_families": ["bi" + str(n) for n in sorted(excluded_families)], "excluded_templates": sorted(set(manifest["templates"]) - set(names)),
               "excluded_pool_rows": skipped, "retained_prototypes": names, "template_counts": template_counts,
               "template_allocation": "equal weights; largest remainder; numeric family then template ID tie break",
               "country_templates": country_templates, "country_weights": {"China": 70, **{country: 15 for country in controls}},
               "control_countries": controls, "country_control_selection": "lexicographically first two values in the country-pool intersection, unless explicitly supplied",
               "contexts_per_variant": contexts_per_variant, "context_selection": "first distinct residual tuples by stable pool record ID then canonical value; shared across country constants within each structural variant",
               "structural_allocation": "equal weights per country; largest remainder in canonical structural-value order",
               "context_allocation": "equal weights per structural/country variant; largest remainder in stable selected-context order",
               "country_distribution_is_synthetic_cross_product": True,
               "parameter_pool": str(parameter_pool), "parameter_pool_sha256": source_hashes[str(parameter_pool)],
               "parameter_pool_dataset": parameter_pool_dataset, "target_dataset_existence_verified": False,
               "distribution_uses_query_timings": False, "source_mapping_corrections": corrections,
               "query_count": len(queries), "input_event_records": len(records), "aggregated_history_records": len(history),
               "context_counts": profiles, "online_pipeline_query_ids": [q["id"] for q in queries if q["online_pipeline"]]}
    provenance = {"format_version": 1, "source_sha256": source_hashes,
                  "implementation_sha256": {str(Path(__file__).resolve()): sha256(Path(__file__).read_bytes()),
                                             str(ROOT / "myscripts/enumerate_bi_history.py"): sha256((ROOT / "myscripts/enumerate_bi_history.py").read_bytes())},
                  "database_opened": False, "queries_executed": 0, "measured_query_costs_used": False,
                  "runtime_timings_used": False, "original_sources_modified": False}
    return {"files": output_files, "manifest": new_manifest, "history": history,
            "designed-records": records, "workload": {"format_version": 1, "total_requests": requests,
                                                       "excluded_families": sorted(excluded_families),
                                                       "queries": queries, "candidate_generation_allowed": True,
                                                       "history_kind": profile["history_kind"]},
            "lineage": {"format_version": 1, "records": lineage}, "profile": profile, "provenance": provenance}


def write_history(output: Path, bundle: dict) -> None:
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    for relative, text in bundle["files"].items():
        path = output / relative
        if not path.resolve().is_relative_to(output.resolve()):
            raise ValueError("Output file escapes history directory")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for name, value in bundle.items():
        if name != "files":
            (output / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False, indent=2,
                                                           sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    (output / "completed.json").write_text(json.dumps({"status": "passed", "requests": bundle["profile"]["requests"],
                                                      "query_count": bundle["profile"]["query_count"],
                                                      "artifact_sha256": {path.name: sha256(path.read_bytes())
                                                                          for path in sorted(output.glob("*.json"))}}, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--parameter-pool", type=Path, default=DEFAULT_POOL)
    parser.add_argument("--parameter-pool-dataset", default="SF1")
    parser.add_argument("--contexts-per-variant", type=int, default=2)
    parser.add_argument("--requests", type=int, default=100000)
    parser.add_argument("--control-countries", nargs=2)
    parser.add_argument("--include-all-families", action="store_true",
                        help="Include BI14 and BI15 with the same explicit parameter/provenance contract")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    bundle = design_history(args.manifest, args.parameter_pool, requests=args.requests,
                            contexts_per_variant=args.contexts_per_variant,
                            control_countries=args.control_countries,
                            parameter_pool_dataset=args.parameter_pool_dataset,
                            include_all_families=args.include_all_families)
    write_history(args.output, bundle)
    print(json.dumps({"status": "passed", "output": str(args.output.resolve()),
                      "requests": args.requests, "query_count": bundle["profile"]["query_count"],
                      "control_countries": bundle["profile"]["control_countries"]}))


if __name__ == "__main__":
    main()
