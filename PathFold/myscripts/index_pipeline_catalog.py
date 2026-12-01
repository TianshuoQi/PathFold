#!/usr/bin/env python3
"""Prepare BI15/19/20 producer-consumer experiments without opening a database.

Full-request and consumer-only costs have different prerequisite contracts.
This module emits clone setup, parameterized consumers and validation probes;
it does not execute, approve a manual replacement, or invent missing timings.
"""
from __future__ import annotations

import argparse
import copy
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path

if __package__:
    from .enumerate_bi_history import instantiate_query
    from .export_index_fill_document import final_projection
    from .index_runtime_workload import bind_query_parameters
    from .manual_index_catalog import TEMPLATE_ROOT, dependency_closure, make_catalog, runtime_markers
    from .rewrite_index_query import decode, ident, tokens
else:
    from enumerate_bi_history import instantiate_query
    from export_index_fill_document import final_projection
    from index_runtime_workload import bind_query_parameters
    from manual_index_catalog import TEMPLATE_ROOT, dependency_closure, make_catalog, runtime_markers
    from rewrite_index_query import decode, ident, tokens


PIPELINES = {
    "bi15a": {"source": "bi15-weight", "manual": "M-knows_bi15_weight", "default": "1.0"},
    "bi19a": {"source": "bi19-weight", "manual": "M-knows_bi19_weight", "default": "10000000000000.0"},
    "bi20": {"source": "bi20-weight", "manual": "M-knows_bi20_weight", "default": "10000000000000.0"},
}

CONTRACTS = {
    "full_request": {
        "id": "full_request", "name": "Original producer update followed by consumer on every request",
        "baseline_timed_stages": ["original_producer_update", "baseline_consumer"],
        "manual_timed_stages": ["manual_consumer"],
        "baseline_source_state": "computed_online_for_each_request",
        "manual_source_state": "candidate_materialized_and_full_domain_validated",
        "objective": "Time of all online query stages per request, weighted by the same arrival frequency.",
        "producer_write_policy": "The original MATCH/SET producer is an online query stage in this contract; time its actual execution, including the writes it performs. Offline selected-view FILL/DDL and maintenance remain outside the objective.",
        "storage_policy": "Use the immutable input graph as the persistent-storage reference. Charge selected persistent weight/source fields once; do not discount them using a baseline clone that has already allocated online producer scratch output. Report transient baseline state separately.",
        "measurement_policy": "Time each complete request as one sequential sample. Do not call a sum of independently collected medians an end-to-end request median.",
        "diagnostic_only": "A read-only producer SELECT plus an already populated consumer measures compute-only composition. It does not include the per-request handoff/write and must not be reported as a full physical request.",
    },
    "consumer_only": {
        "id": "consumer_only", "name": "Consumer with original weights already computed and validated",
        "baseline_timed_stages": ["baseline_consumer"],
        "manual_timed_stages": ["manual_consumer"],
        "baseline_source_state": "preexisting_verified_original_weights",
        "manual_source_state": "preexisting_verified_equivalent_weights",
        "objective": "Consumer time only, weighted by the same arrival frequency; producer execution is outside this contract, not a measured zero.",
        "producer_savings": "No saved producer computation may be credited in this contract.",
        "storage_policy": "Original preexisting weights are a shared prerequisite of both arms. Charge only additional selected physical objects; report this different baseline explicitly.",
        "measurement_policy": "Time consumers under the same immutable graph, parameter values, engine and resource context.",
    },
}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def checked_text(root, spec, purpose):
    path = root / spec["file"]
    text = path.read_text()
    actual = hashlib.sha256(text.encode()).hexdigest()
    if spec.get("sha256") and spec["sha256"] != actual:
        raise ValueError("Source hash drift for " + purpose + ": " + str(path))
    return text, actual


def replace_weight_property(query, original, replacement):
    """Replace only WSHORTEST's weight identifier and property accesses."""
    ts, edits = tokens(query), []
    for i, token in enumerate(ts):
        if token["kind"] != "word" and not token["text"].startswith("`"):
            continue
        if decode(token["text"]) != original:
            continue
        property_access = i > 0 and ts[i - 1]["text"] == "."
        path_weight = i > 1 and ts[i - 1]["text"] == "(" and ts[i - 2]["text"].upper() == "WSHORTEST"
        if property_access or path_weight:
            edits.append((token["begin"], token["end"], ident(replacement)))
    if not edits:
        raise ValueError("Consumer has no declared weight access: " + original)
    for start, end, value in reversed(edits):
        query = query[:start] + value + query[end:]
    return query


def producer_projection(source):
    source, stage = final_projection(source)
    if len(stage["items"]) != 3:
        raise ValueError("Weight producer requires two graph keys and one scalar value")
    items = [item["expression"] for item in stage["items"]]
    return source[:stage["projection"]] + "RETURN ", [items[0] + ".id", items[1] + ".id", items[2]]


def producer_fill(source, property_name, default):
    prefix, items = producer_projection(source)
    return {
        "property": property_name,
        "ddl": "ALTER TABLE KNOWS ADD IF NOT EXISTS " + ident(property_name) + " DOUBLE DEFAULT " + default + ";",
        "fill": "FILL KNOWS(" + ident(property_name) + ") FROM (\n" + prefix + ", ".join(items) + "\n);",
    }


def manual_commands(catalog, target):
    by_id = {candidate["id"]: candidate for candidate in catalog["candidates"]}
    order = dependency_closure(catalog, [target])
    commands, seen = [], set()
    for cid in order:
        for ddl in by_id[cid]["schema_statements"]:
            if ddl not in seen:
                commands.append(ddl)
                seen.add(ddl)
        commands.append(by_id[cid]["build_statement"])
    return order, commands


def make_pipeline_catalog(template_root=TEMPLATE_ROOT, manifest_path=None, manual_catalog=None):
    root = Path(template_root)
    manifest_path = Path(manifest_path) if manifest_path else root / "enumeration/manifest-with-provenance.json"
    manifest = json.loads(manifest_path.read_text())
    catalog = manual_catalog or make_catalog(root)
    manual_by_id = {candidate["id"]: candidate for candidate in catalog["candidates"]}
    pipelines = {}
    for template, config in PIPELINES.items():
        spec = manifest["templates"][template]
        source_spec = manifest["computation_sources"][config["source"]]
        if spec.get("computation_sources") != [config["source"]] or source_spec.get("depends_on"):
            raise ValueError("Pipeline source dependency drift: " + template)
        source, source_hash = checked_text(root, source_spec, config["source"])
        producer_update, update_hash = checked_text(root, source_spec["provenance"], "original producer " + template)
        consumer, consumer_hash = checked_text(root, spec, "consumer " + template)
        for text in (source, producer_update):
            if runtime_markers(text):
                raise ValueError("Runtime parameters must not enter a producer definition")
        outputs = source_spec["catalog_projections"]
        if len(outputs) != 1 or outputs[0]["relationship_type"] != "KNOWS" or outputs[0]["key_columns"] != [0, 1] or outputs[0]["value_column"] != 2:
            raise ValueError("Unsupported weight producer projection")
        original_property = outputs[0]["property"]
        # Only execution queries get runtime placeholders; producer definitions
        # remain identical for every person/company/city parameter combination.
        placeholders = {name: None for name in spec["parameter_types"]}
        baseline_consumer, _ = instantiate_query(consumer, spec, placeholders, template, specialize=False)
        manual = manual_by_id[config["manual"]]
        if len(manual["properties"]) != 1:
            raise ValueError("Manual weight output is not a scalar field")
        manual_property = manual["properties"][0]
        manual_consumer = replace_weight_property(baseline_consumer, original_property, manual_property)
        reference_property = "ivp_" + template + "_original_weight"
        reference_consumer = replace_weight_property(baseline_consumer, original_property, reference_property)
        baseline_build = producer_fill(source, original_property, config["default"])
        reference_build = producer_fill(source, reference_property, "-1.0")
        build_order, builds = manual_commands(catalog, config["manual"])
        prefix, items = producer_projection(source)
        source_rows = prefix + ", ".join([items[0] + " AS sourceId", items[1] + " AS targetId", items[2] + " AS weight"])
        reference = "k." + ident(reference_property)
        actual = "k." + ident(manual_property)
        mismatch = reference + " IS NULL OR " + actual + " IS NULL OR " + reference + " < 0 OR " + reference + " <> " + actual
        probes = {
            "unique_knows_endpoint_violations": "MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) WITH a.id AS sourceId,b.id AS targetId,count(k) AS n WHERE n<>1 RETURN sourceId,targetId,n ORDER BY sourceId,targetId",
            "edge_count": "MATCH(:PERSON)-[k:KNOWS]->(:PERSON) RETURN count(k) AS edgeCount",
            "original_computation_rows": source_rows,
            "complete_weight_rows": "MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN a.id AS sourceId,b.id AS targetId," + reference + " AS expectedWeight," + actual + " AS manualWeight ORDER BY sourceId,targetId",
            "weight_mismatch_rows": "MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) WHERE " + mismatch + " RETURN a.id AS sourceId,b.id AS targetId," + reference + " AS expectedWeight," + actual + " AS manualWeight ORDER BY sourceId,targetId",
            "original_weight_rows": "MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN a.id AS sourceId,b.id AS targetId," + reference + " AS weight ORDER BY sourceId,targetId",
            "manual_weight_rows": "MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN a.id AS sourceId,b.id AS targetId," + actual + " AS weight ORDER BY sourceId,targetId",
        }
        if template == "bi15a":
            probes["reply_interactions_without_unique_eligible_forum"] = (
                "MATCH(pA:PERSON)-[:KNOWS]->(pB:PERSON) "
                "MATCH(pA)<-[:HASCREATOR]-(m1:COMMENT:POST)-[:REPLYOF]-(m2:COMMENT:POST)-[:HASCREATOR]->(pB) "
                "OPTIONAL MATCH(m1)-[:REPLYOF*0..]->(:POST)<-[:CONTAINEROF]-(forum:FORUM) "
                "WITH pA,pB,m1,m2,count(forum) AS eligibleCount WHERE eligibleCount<>1 "
                "RETURN pA.id AS sourceId,pB.id AS targetId,m1.id AS message1Id,m2.id AS message2Id,eligibleCount")
        recipes = {}
        for contract, declaration in CONTRACTS.items():
            recipes[contract] = {
                "contract_id": contract,
                "baseline": {"timed_stages": declaration["baseline_timed_stages"], "cost_seconds": None,
                             "source_state": declaration["baseline_source_state"]},
                "manual": {"timed_stages": declaration["manual_timed_stages"], "cost_seconds": None,
                           "source_state": declaration["manual_source_state"], "requires": build_order,
                           "admission_status": "unknown_until_full_weight_and_parameter_result_validation"},
                "excluded_from_objective": ["schema preparation", "offline index construction", "maintenance"],
                "selection_status": "not_ready_unmeasured",
            }
        pipelines[template] = {
            "template_id": template, "producer_id": config["source"], "parameter_spec": spec,
            "producer": {"read_only_query": source, "original_update_query": producer_update,
                         "read_only_cost_scope": "compute_only_diagnostic; not a complete physical request",
                         "source_file": source_spec["file"], "source_sha256": source_hash,
                         "original_update_file": source_spec["provenance"]["file"], "original_update_sha256": update_hash,
                         "original_property": original_property, "default_weight": config["default"],
                         "required_constraints": source_spec.get("required_constraints", {}),
                         "baseline_build": baseline_build},
            "consumers": {"baseline": baseline_consumer, "manual": manual_consumer,
                          "validation_reference": reference_consumer,
                          "baseline_file": spec["file"], "baseline_sha256": consumer_hash,
                          "manual_derivation": "Replace only weight accesses in the authoritative baseline; retain OPTIONAL, endpoints, sentinels, ordering and limits."},
            "manual_materialization": {"target_candidate": config["manual"], "output_property": manual_property,
                                       "build_order": build_order, "commands": builds,
                                       "semantic_corrections": copy.deepcopy(manual.get("semantic_corrections", [])),
                                       "weight_equivalence": "unknown", "consumer_equivalence": "unknown",
                                       "semantic_risk": (("Corrected BI15 materialization retains the original producer's root-post/forum eligibility join. Validate every directed KNOWS weight before comparing consumer results."
                                                          if any(c.get("id") == "bi15_preserve_root_forum_eligibility" for c in manual.get("semantic_corrections", [])) else
                                                          "Legacy manual BI15 counts replies without the original root-post/forum eligibility join. Equality is not assumed even on SF1; validate every directed KNOWS weight.")
                                                         if template == "bi15a" else
                                                         "Validate every directed KNOWS weight, including no-interaction/no-university sentinel and orientation; equal consumer results on empty cases are insufficient.")},
            "validation": {"reference_property": reference_property,
                           "reference_commands": [reference_build["ddl"], reference_build["fill"]],
                           "probes": probes, "complete_export_required": True,
                           "comparison": "Exact typed endpoint keys and all weight values; both export lengths must equal the independent KNOWS edge-count probe, with unique endpoints, nonempty complete export, no truncation/timeouts or default -1 reference values.",
                           "consumer_validation": "Compare authoritative and manual consumers for all scheduled training/holdout parameter instances with typed ordered result signatures; include nonempty results and existing disconnected endpoints.",
                           "audit_storage": "Reference audit field belongs only to a validation clone. Exclude that clone from performance/storage measurement; never subtract it from a measured selected-set size without a clean retest."},
            "contracts": recipes,
            "clone_policy": "Original data remains read-only. Use separate owned clones for baseline, selected-manual and weight validation; BI19/20 manual writes reuse original property names, so same-clone sequential arms would overwrite each other.",
        }
    return {"format": "index_pipeline_catalog_v1", "executes_database": False,
            "manifest": str(manifest_path.resolve()), "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
            "contracts": copy.deepcopy(CONTRACTS), "pipelines": pipelines,
            "unsupported_claims": ["No measured runtime or speedup", "No automatic admission of manual producer equivalence", "No zero substitution for missing stage costs", "No mixing full-request and consumer-only curves"]}


def instantiate_pipeline(pipeline, parameters):
    """Bind only consumer requests; return producer definitions unchanged."""
    return {"template_id": pipeline["template_id"], "parameters": copy.deepcopy(parameters),
            "producer": copy.deepcopy(pipeline["producer"]),
            "consumers": {name: bind_query_parameters(pipeline["consumers"][name], pipeline["parameter_spec"], parameters)
                          for name in ("baseline", "manual", "validation_reference")}}


def pipeline_request_job(pipeline, parameters, *, contract_id, arm, query_id):
    """Prepare one sequential runner sample; this does not admit a design.

    All prerequisite weight/result validations still belong to the experiment
    controller. Full-request producers execute inside every warmup/timed call,
    while schema preparation and selected FILLs are separate offline commands.
    """
    if contract_id not in CONTRACTS or arm not in ('baseline', 'manual'):
        raise ValueError('Unknown pipeline contract or arm')
    instance = instantiate_pipeline(pipeline, parameters)
    online = ([instance['producer']['original_update_query']]
              if contract_id == 'full_request' and arm == 'baseline' else [])
    return {'id': query_id, 'cypher': instance['consumers'][arm],
            'online_commands': online, 'ordered': True,
            'pipeline_contract': contract_id,
            'timed_stages': CONTRACTS[contract_id][arm + '_timed_stages'],
            'required_source_state': CONTRACTS[contract_id][arm + '_source_state'],
            'prerequisites_verified': False,
            'admission_note': 'Preparation only. Validate declared source state, full weights and consumer results before accepting costs.'}


def compare_weight_rows(original_rows, manual_rows, *, complete=False, expected_edge_count=None):
    """Validate complete endpoint/weight exports; empty or truncated is unknown."""
    if not complete:
        return {"status": "unknown", "reason": "Complete, untruncated exports are required"}
    if expected_edge_count is None:
        return {"status": "unknown", "reason": "Independent KNOWS edge-count probe is required"}
    if isinstance(expected_edge_count, bool) or not isinstance(expected_edge_count, int) or expected_edge_count < 0:
        return {"status": "failed", "reason": "Invalid independent edge count"}
    def inventory(rows):
        result = {}
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) != 3:
                raise ValueError("Expected [sourceId,targetId,weight] rows")
            source, target, weight = row
            if isinstance(source, bool) or not isinstance(source, int) or isinstance(target, bool) or not isinstance(target, int):
                raise ValueError("KNOWS endpoints require typed integer primary IDs")
            if isinstance(weight, bool) or not isinstance(weight, (int, float, Decimal)):
                raise ValueError("Missing/NULL weight")
            try:
                value = Decimal(str(weight))
            except InvalidOperation as error:
                raise ValueError("Invalid weight") from error
            if not value.is_finite() or value <= 0:
                raise ValueError("Weights must be finite and positive; -1 indicates an unfilled reference")
            if (source, target) in result:
                raise ValueError("Duplicate KNOWS endpoint pair")
            result[source, target] = value
        return result
    try:
        original, manual = inventory(original_rows), inventory(manual_rows)
    except ValueError as error:
        return {"status": "failed", "reason": str(error)}
    if not original and not manual:
        return {"status": "unknown", "reason": "Empty exports do not validate the SF1 weight domain"}
    if len(original) != expected_edge_count or len(manual) != expected_edge_count:
        return {"status": "failed", "reason": "Export count differs from independent KNOWS edge count",
                "expected_edge_count": expected_edge_count, "original_edge_count": len(original), "manual_edge_count": len(manual)}
    mismatches = sorted(key for key in set(original) | set(manual) if original.get(key) != manual.get(key))
    return {"status": "passed" if not mismatches else "failed", "original_edge_count": len(original),
            "manual_edge_count": len(manual), "mismatch_count": len(mismatches),
            "mismatch_examples": [{"sourceId": key[0], "targetId": key[1],
                                   "original": str(original[key]) if key in original else None,
                                   "manual": str(manual[key]) if key in manual else None} for key in mismatches[:20]],
            "original_sha256": digest(sorted((a, b, str(v)) for (a, b), v in original.items())),
            "manual_sha256": digest(sorted((a, b, str(v)) for (a, b), v in manual.items())),
            "scope": "Supplied complete exports only; caller must record dataset/engine/source hashes. Consumer result validation is still required."}


def validate_stage_costs(contract_id, arm, stage_costs):
    """Return a declared component sum, never an inferred end-to-end median."""
    if contract_id not in CONTRACTS or arm not in ("baseline", "manual"):
        raise ValueError("Unknown pipeline contract or arm")
    expected = CONTRACTS[contract_id][arm + "_timed_stages"]
    extras = set(stage_costs) - set(expected)
    if extras:
        raise ValueError("Costs from another contract or out-of-objective stages: " + ", ".join(sorted(extras)))
    missing = [stage for stage in expected if stage not in stage_costs or stage_costs[stage] is None]
    if missing:
        return {"status": "unknown", "component_sum_seconds": None, "missing_stages": missing}
    total = Decimal(0)
    for stage in expected:
        record = stage_costs[stage]
        if not isinstance(record, dict) or record.get("contract_id") != contract_id or record.get("unit") != "seconds":
            raise ValueError("Stage cost must identify its exact contract and seconds unit")
        try:
            value = Decimal(str(record.get("value")))
        except InvalidOperation as error:
            raise ValueError("Unknown or invalid stage cost") from error
        if not value.is_finite() or value <= 0:
            raise ValueError("Stage cost must be positive; missing work is not zero")
        total += value
    return {"status": "components_available", "component_sum_seconds": str(total),
            "scope": "Sum of supplied stage costs only; an end-to-end sample median requires joint sequential request samples."}


def report(catalog):
    return """# BI15 / BI19 / BI20 producer–consumer experiment preparation

This directory only generates experiment inputs; it has not run the database and gives no run time or speedup conclusions. The original templates and the current collector are unchanged.

| Contract | Baseline timing per request | Manual timing per request | Required conditions |
|---|---|---|---|
| full_request | original MATCH/SET producer → consumer | manual consumer | domain-wide manual weight equivalence passes; the source is answered by the selected materialization |
| consumer_only | consumer with the correct original weights already present | consumer with equivalent manual weights already present | the precomputation premise is declared and verified explicitly; saved producer time cannot be claimed |

Recomputing the producer per request is an explicit experimental assumption. If the system actually precomputes the weights, use consumer_only; the benefit of full_request cannot be claimed as an optimization of that system. The writes done by SET in the original producer are necessary steps of the online query under this contract; the offline DDL/FILL, construction and maintenance costs of the selected indexes are still excluded from the objective.

The read-only original-producer-read.cypher is the computation expression kept from the manifest, suited to validation and computation cost diagnosis. Adding the read-only computation to a consumer with prefilled weights omits the per-request result transfer/write and cannot be called a measurement of the complete physical request. The sum of two independent medians cannot be called the median of the whole request time either.

## Preparation interface

```python
from myscripts.index_pipeline_catalog import (
    make_pipeline_catalog, instantiate_pipeline,
    compare_weight_rows, validate_stage_costs,
)

catalog = make_pipeline_catalog()
bi15 = catalog["pipelines"]["bi15a"]
request = instantiate_pipeline(bi15, {"person1Id": 1, "person2Id": 2})
# The producer definition is not parameterized; only the consumer's request parameters are bound here.

# The actual executor provides two full exports and a separate count(KNOWS) result.
# validation = compare_weight_rows(original, manual,
#                                 complete=True, expected_edge_count=knows_count)
```

catalog.json contains the full clone preparation steps, original text hashes, dependency closure, both contracts, parameter specifications and validation queries. Each template directory also exports the baseline/manual weight build statements and three consumers: baseline, manual and validation_reference.

## Validation and isolation

The BI19/BI20 manual and original producers use the same weight property name; building them one after the other on the same clone overwrites, so they cannot be two independent experiment groups. Use separate baseline/manual clones, and write the original computation into the ivp_*_original_weight fields in a separate audit clone. The audit fields default to -1 so that an unfilled state is not taken as a valid weight; that audit clone cannot be used for final storage or performance measurement.

First check that KNOWS endpoint pairs are unique, then compare the length of the two full weight exports with an independent edge count probe and compare the values exactly per endpoint. Duplicate keys, missing keys, NULL, non-finite values, unfilled -1, timeouts or truncation must not pass. Empty results stay unknown. All training and held-out parameters still need validation of the type, row values, order and non-empty results of the final consumer; BI15 includes endpoints that exist but are not connected.

The original BI15 weight includes the root POST / FORUM eligibility of the reply messages, which the manual reply counts do not join. The tool defaults to weight_equivalence=unknown; source data that follows the usual LDBC structure does not prove that the two are equal. Extra eligibility probes locate differences, and admission is still based on full per-edge weight and consumer result validation.

The persistent space of full_request is measured against the immutable input graph and includes the selected manual weights and dependent fields; a baseline clone that already allocated the temporary output of the online computation cannot be used to offset index space. consumer_only explicitly takes the correct original weights as a shared existing condition, so the two curves have different premises and cannot be mixed into one objective value.

## Reproduction

```bash
python myscripts/index_pipeline_catalog.py \\
  --output logs/index-optimization/pipelines
python -m unittest tests.unittest.test_index_pipeline_catalog -v
```
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template-root", type=Path, default=TEMPLATE_ROOT)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    catalog = make_pipeline_catalog(args.template_root, args.manifest)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n")
    (args.output / "README.md").write_text(report(catalog))
    for name, pipeline in catalog["pipelines"].items():
        folder = args.output / name
        folder.mkdir(exist_ok=True)
        build = pipeline["producer"]["baseline_build"]
        (folder / "baseline-weight-setup.cypher").write_text(build["ddl"] + "\n" + build["fill"] + "\n")
        (folder / "original-producer-update.cypher").write_text(pipeline["producer"]["original_update_query"])
        (folder / "original-producer-read.cypher").write_text(pipeline["producer"]["read_only_query"])
        (folder / "manual-weight-setup.cypher").write_text("\n".join(s.rstrip(";") + ";" for s in pipeline["manual_materialization"]["commands"]) + "\n")
        (folder / "audit-reference-setup.cypher").write_text("\n".join(pipeline["validation"]["reference_commands"]) + "\n")
        for variant in ("baseline", "manual", "validation_reference"):
            (folder / (variant + "-consumer.cypher")).write_text(pipeline["consumers"][variant])
    print(json.dumps({"pipelines": list(catalog["pipelines"]), "contracts": list(CONTRACTS), "executes_database": False}))


if __name__ == "__main__":
    main()
