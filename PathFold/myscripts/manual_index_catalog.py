#!/usr/bin/env python3
"""Inventory BI manual views and explicit corrections without specializing them.

The curated shared build units are anchored to the checked-in manual files.
Corrections preserve the legacy statements, hashes and derivation provenance.
All units are parameter independent and retain explicit dependencies.
The generated scripts are for an owned, clean experimental database clone.
This module never opens a database and never modifies the source templates.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
from pathlib import Path

if __package__:
    from .enumerate_bi_history import cypher_tokens
else:
    from enumerate_bi_history import cypher_tokens


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_ROOT = ROOT / "examples/cpp/query_templates/ldbc-bi"


def statements(text):
    """Split semicolons outside literals; remove comments without fusing tokens."""
    chunks, current = [], []
    for kind, token in cypher_tokens(text):
        if kind == "comment":
            current.append(" ")
        elif token == ";":
            if "".join(current).strip():
                chunks.append("".join(current).strip())
            current = []
        else:
            current.append(token)
    if "".join(current).strip():
        chunks.append("".join(current).strip())
    return chunks


def runtime_markers(text):
    tokens = [(kind, value) for kind, value in cypher_tokens(text)
              if kind not in ("comment", "space")]
    markers = {value for kind, value in tokens if kind == "parameter"}
    if any("{}" in value for kind, value in tokens if kind == "quoted"):
        markers.add("legacy:{}")
    if any(tokens[i][1] == "{" and tokens[i + 1][1] == "}"
           for i in range(len(tokens) - 1)):
        markers.add("legacy:{}")
    return sorted(markers)


def signature(text):
    return [(kind, value.upper() if kind == "word" else value)
            for kind, value in cypher_tokens(text)
            if kind not in ("comment", "space") and value != ";"]


def fill_target(statement):
    match = re.match(r"FILL\s+(\w+)\s*\(([^)]*)\)\s+FROM\s*\(", statement, re.I)
    if not match:
        return None
    return match.group(1).upper(), tuple(x.strip() for x in match.group(2).split(",") if x.strip())


def schema_target(statement):
    match = re.match(r"ALTER\s+TABLE\s+(\w+)\s+ADD\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\b", statement, re.I)
    if match:
        return match.group(1).upper() + "." + match.group(2)
    match = re.match(r"CREATE\s+REL\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\b", statement, re.I)
    return match.group(1).upper() if match else None


# These units describe the existing manual designs, not newly enumerated ones.
# A multi-column FILL is one build unit; two subsets of its columns are not
# additional materializations or independently chargeable duplicate storage.
UNITS = [
    ("person_country", "PERSON", ("countryName",), ("bi3", "bi10", "bi11", "bi13"), ()),
    ("root_post", "ROOT_POST", (), ("bi3", "bi9", "bi17"), ()),
    ("forum_tagclass_count", "BI3_FORUM_TAGCLASS", (), ("bi3",), ("root_post",)),
    ("forum_person_message_count", "BI4_MESSAGE_COUNT", (), ("bi4",), ()),
    ("comment_like_count", "COMMENT", ("likeCount",), ("bi5",), ()),
    ("comment_reply_count", "COMMENT", ("replyCount",), ("bi5",), ()),
    ("post_like_count", "POST", ("likeCount",), ("bi5",), ()),
    ("post_reply_count", "POST", ("replyCount",), ("bi5",), ()),
    ("person_like_count", "PERSON", ("likeCount",), ("bi6",), ()),
    ("knows_reply_fwd", "KNOWS", ("bi14_case1_fwd", "bi15_post_fwd", "bi14_case2_rev"), ("bi14a", "bi15a", "bi19a"), ()),
    ("knows_reply_rev", "KNOWS", ("bi14_case1_rev", "bi15_post_rev", "bi14_case2_fwd"), ("bi14a", "bi15a", "bi19a"), ()),
    ("knows_like_fwd", "KNOWS", ("bi14_case3_fwd", "bi14_case4_rev"), ("bi14a",), ()),
    ("knows_like_rev", "KNOWS", ("bi14_case3_rev", "bi14_case4_fwd"), ("bi14a",), ()),
    ("knows_bi19_weight", "KNOWS", ("weight_bi19",), ("bi19a",), ("knows_reply_fwd", "knows_reply_rev")),
    ("knows_bi20_weight", "KNOWS", ("bi20_weight",), ("bi20",), ()),
    ("root_forum", "ROOT_FORUM", (), ("bi17",), ("root_post",)),
    ("knows_bi15_weight", "KNOWS", ("bi15_weight",), ("bi15a",), ("knows_reply_fwd", "knows_reply_rev")),
]


RISKS = {
    "bi3": ["ROOT_POST must preserve each message's unique root post; forum/tagclass count retains DISTINCT message."],
    "bi4": ["pathfold does not read BI4_MESSAGE_COUNT explicitly. full_param.cypher uses a parameter-specific top-forum flag and loses zero-count members; it is not an eligible multi-parameter rewrite.",
            "A derived summary rewrite must retain the online top-100 country/forum selection and optional zero-count members, and aggregate across selected forums."],
    "bi5": ["Per-query index.cypher declares nullable count properties; shared static schema declares DEFAULT 0. The catalog uses DEFAULT 0 so zero-like/reply messages keep baseline OPTIONAL-count semantics."],
    "bi6": ["pathfold_simplified reads PERSON.likeCount; DISTINCT person1/person2 relies on each message having one creator to reproduce count(DISTINCT like). Use DEFAULT 0 for zero likes."],
    "bi9": ["pathfold text equals baseline; actual use of ROOT_POST must be confirmed in EXPLAIN or by an explicit derived query."],
    "bi10": ["pathfold text equals baseline; retain runtime personId, minPathDistance, country, tagClass and each maxPathDistance structural variant. full_param indexes freeze these and are excluded."],
    "bi11": ["The authoritative baseline is query.cypher, including inclusive TIMESTAMP start/end bounds on all three KNOWS edges; pathfold is identical.",
             "Require nonzero-triangle cases and time-boundary cases; count=0 alone cannot validate a rewrite."],
    "bi13": ["pathfold text equals baseline; retain typed endDate, NULL/OPTIONAL handling and month calculation when replacing only the country lookup."],
    "bi14a": ["full_param.cypher is a parameter-independent explicit read of shared KNOWS summaries despite its filename; edge direction uses START_NODE.",
              "Require both KNOWS orientations, missing optional interactions and equal-score ordering cases."],
    "bi15a": ["Original pathfold/full_param use MATCH WSHORTEST, but baseline uses OPTIONAL MATCH and returns -1.0 for existing disconnected endpoints. The derived query preserves OPTIONAL MATCH.",
              "The archived manual weight aggregation omits baseline's root-post/forum eligibility join. New catalogs derive the final weight directly from the original normalized producer and retain its OPTIONAL eligibility join; uniqueness alone does not guarantee forum participation.",
              "Online baseline producer cost and precomputed weight lookup are different execution contracts; report the complete producer+consumer pipeline consistently."],
    "bi17": ["pathfold only splits MATCH clauses; it does not explicitly read ROOT_POST/ROOT_FORUM. Preserve distinctness, forum inequality, missing membership and the typed delta interval."],
    "bi19a": ["Baseline and manual both read weight_bi19; verify the producer values before path results, preserve the sentinel filter and evaluate the full producer+consumer contract."],
    "bi20": ["Baseline and manual both read bi20_weight; verify all shared-university minima and the no-university sentinel before measuring the complete producer+consumer pipeline."],
}


def dependency_closure(catalog, ids):
    by_id = {unit["id"]: unit for unit in catalog["candidates"]}
    pending, done, visiting = [], set(), set()

    def visit(cid):
        if cid in done:
            return
        if cid in visiting:
            raise ValueError("Manual dependency cycle: " + cid)
        if cid not in by_id:
            raise ValueError("Unknown manual candidate: " + cid)
        visiting.add(cid)
        for dependency in by_id[cid]["build_dependencies"]:
            visit(dependency)
        visiting.remove(cid)
        done.add(cid)
        pending.append(cid)

    for cid in ids:
        visit(cid)
    return pending


def build_script(catalog, ids=None):
    ids = dependency_closure(catalog, ids if ids is not None else [c["id"] for c in catalog["candidates"]])
    by_id = {unit["id"]: unit for unit in catalog["candidates"]}
    result = ["// Apply only to an owned clean database clone. Runtime parameters are forbidden."]
    seen = set()
    for cid in ids:
        unit = by_id[cid]
        result.append("// " + cid)
        for statement in unit["schema_statements"]:
            key = schema_target(statement)
            if key not in seen:
                seen.add(key)
                result.append(statement + ";")
        result.append(unit["build_statement"] + ";")
    return "\n".join(result) + "\n"


def drop_script(catalog, ids=None):
    """Clone teardown only. Selection retests should start from a fresh clone."""
    ids = dependency_closure(catalog, ids if ids is not None else [c["id"] for c in catalog["candidates"]])
    by_id = {unit["id"]: unit for unit in catalog["candidates"]}
    output = ["// Owned-clone teardown only; these names can preexist in the source database."]
    for cid in reversed(ids):
        unit = by_id[cid]
        output.extend(statement + ";" for statement in unit["drop_statements"])
    return "\n".join(output) + "\n"


def validated_presence_property(unit):
    """Return a marker only after verifying its physical FILL/DDL protocol.

    The literal true output is an existence bit, not another business value.
    Consumers must not infer this from the metadata alone.
    """
    presence = unit.get("presence")
    if presence is None:
        return None
    marker = presence.get("property")
    match = re.fullmatch(r"FILL\s+\w+\s*\([^)]*\)\s+FROM\s*\((.*)\)\s*",
                         unit["build_statement"], re.I | re.S)
    returns = list(re.finditer(r"\bRETURN\s+", match.group(1), re.I)) if match else []
    columns = projection_columns(match.group(1)[returns[-1].end():]) if returns else []
    expected_ddl = {tuple(signature(f"ALTER TABLE {unit['table']} ADD IF NOT EXISTS {marker} {typ} DEFAULT false"))
                    for typ in ("BOOL", "BOOLEAN")}
    marker_ddl = [s for s in unit["schema_statements"] if schema_target(s) == unit["table"] + "." + str(marker)]
    if (not isinstance(marker, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", marker)
            or fill_target(unit["build_statement"]) != (unit["table"], tuple(unit["properties"]))
            or unit["properties"][-1:] != [marker]
            or presence.get("projection_index") != len(columns) - 1
            or presence.get("matched_value") is not True or presence.get("default") is not False
            or not columns or signature(columns[-1]) != signature("true")
            or len(marker_ddl) != 1 or tuple(signature(marker_ddl[0])) not in expected_ddl):
        raise ValueError("Invalid manual presence protocol: " + unit["id"])
    return marker


def make_catalog(root=TEMPLATE_ROOT):
    root = Path(root)
    files = {p.relative_to(root).as_posix(): p.read_text() for p in root.glob("bi*/index.cypher")}
    for name in ("all_static_indexes.cypher", "static_index_schema.cypher"):
        files[name] = (root / name).read_text()
    weight_source_file = "enumeration/computation-sources/bi15-weight.cypher"
    files[weight_source_file] = (root / weight_source_file).read_text()
    parsed = {name: statements(text) for name, text in files.items()}
    schema = {schema_target(s): s for s in parsed["static_index_schema.cypher"] if schema_target(s)}
    for owner in ("bi17", "bi15a"):
        for s in parsed[owner + "/index.cypher"]:
            if schema_target(s) and schema_target(s) not in schema:
                schema[schema_target(s)] = s
    builds = {fill_target(s): s for s in parsed["all_static_indexes.cypher"] if fill_target(s)}
    # Prefer FILL to the legacy MATCH SET equivalent, retaining the manual definition.
    for owner in ("bi20", "bi17", "bi15a"):
        for s in parsed[owner + "/index.cypher"]:
            if fill_target(s) and fill_target(s) not in builds:
                builds[fill_target(s)] = s
    candidates = []
    for key, table, props, owners, deps in UNITS:
        target = (table, props)
        if target not in builds:
            raise ValueError("Manual source drift: missing FILL target " + repr(target))
        build = builds[target]
        original_build = build
        corrections = []
        presence = None
        if key == "person_country":
            # A missing path must not look like an existing country named ''.
            # The engine rejects DEFAULT NULL, so carry an explicit existence
            # bit in the same FILL and guard every inline lookup with it.
            match = re.fullmatch(r"FILL\s+PERSON\s*\(countryName\)\s+FROM\s*\((.*)\)\s*", build, re.I | re.S)
            returns = list(re.finditer(r"\bRETURN\s+", match.group(1), re.I)) if match else []
            if len(returns) != 1 or signature(match.group(1)[returns[0].end():]) != signature("person.id, country.name"):
                raise ValueError("Person-country manual source output drift")
            marker = "countryName_present"
            presence = {"property": marker, "projection_index": 2, "matched_value": True, "default": False}
            corrections.append({
                "id": "person_country_preserve_missing_path",
                "reason": "An empty string is a valid runtime country value. Preserve MATCH participation separately from the scalar default.",
                "source_file": "all_static_indexes.cypher",
                "source_sha256": hashlib.sha256(files["all_static_indexes.cypher"].encode()).hexdigest(),
                "original_build_statement": original_build,
                "original_definition_sha256": hashlib.sha256(json.dumps(signature(original_build)).encode()).hexdigest(),
                "original_properties": list(props),
                "original_schema_statements": [schema[table + "." + prop] for prop in props],
            })
            props = (*props, marker)
            schema[table + "." + marker] = f"ALTER TABLE {table} ADD IF NOT EXISTS {marker} BOOL DEFAULT false"
            build = "FILL PERSON(countryName, countryName_present) FROM (" + match.group(1) + ", true)"
        if key == "knows_bi15_weight":
            # The legacy shared reply summaries omit the producer's root/forum
            # participation test. Keep those summaries unchanged for BI14/19;
            # only the final BI15 weight uses its authoritative full producer.
            source = parsed[weight_source_file]
            if len(source) != 1:
                raise ValueError("BI15 normalized producer must contain one query")
            returns = list(re.finditer(r"\bRETURN\s+", source[0], re.I))
            if len(returns) != 1 or signature(source[0][returns[0].end():]) != signature(
                    "pA, pB, 1.0 / (w + 1.0) AS weight"):
                raise ValueError("BI15 normalized producer output drift")
            build = "FILL KNOWS(bi15_weight) FROM (\n" + source[0][:returns[0].start()] + (
                "RETURN pA.id, pB.id, 1.0 / (w + 1.0))")
            corrections.append({
                "id": "bi15_preserve_root_forum_eligibility",
                "reason": "At-most-one root/container does not imply a matching forum. Preserve the original OPTIONAL reply/root/forum join, including its multiplicity and zero-sum default.",
                "source_file": weight_source_file,
                "source_sha256": hashlib.sha256(files[weight_source_file].encode()).hexdigest(),
                "original_build_statement": original_build,
                "original_definition_sha256": hashlib.sha256(json.dumps(signature(original_build)).encode()).hexdigest(),
                "original_build_dependencies": ["M-" + d for d in deps],
            })
            deps = ()
        if runtime_markers(build):
            raise ValueError("Runtime parameter in supposedly independent manual view: " + key)
        targets = [table + "." + p for p in props] if props else [table]
        ddl = [schema[t] for t in targets]
        origins = []
        for filename, items in parsed.items():
            for index, statement in enumerate(items):
                found = fill_target(statement)
                if found and found[0] == table and set(found[1]).issubset(props) and (bool(found[1]) == bool(props)):
                    origins.append({"file": filename, "statement": index + 1, "target_properties": list(found[1]),
                                    "exact_selected_build": signature(statement) == signature(build)})
        if key == "knows_bi15_weight":
            origins.append({"file": weight_source_file, "statement": 1,
                            "target_properties": list(props), "exact_selected_build": False,
                            "role": "corrected_producer_graph_keys_converted_to_fill_ids"})
        candidates.append({
            "id": "M-" + key, "name": key, "table": table, "properties": list(props),
            "owners": list(owners), "runtime_parameter_independent": True,
            "build_dependencies": ["M-" + d for d in deps],
            "retained_dependency_policy": "Conservative: retain and charge dependency closure; temporary build inputs may be dropped only in a separately validated physical plan.",
            "schema_statements": ddl, "build_statement": build,
            "drop_statements": ([f"ALTER TABLE {table} DROP IF EXISTS {p}" for p in props]
                                if props else [f"DROP TABLE IF EXISTS {table}"]),
            "origins": origins,
            "semantic_corrections": corrections,
            **({"presence": presence} if presence else {}),
            "definition_sha256": hashlib.sha256(json.dumps(signature(build)).encode()).hexdigest(),
            "physical_backend": "native_fill_property_or_relationship",
            "storage_bytes": None, "storage_status": "unmeasured",
            "correctness_status": "requires_nonempty_multi_parameter_execution_validation",
        })
    excluded = []
    for filename, items in sorted(parsed.items()):
        if not filename.endswith("/index.cypher"):
            continue
        invalid = [{"statement": i + 1, "runtime_markers": runtime_markers(s), "cypher": s}
                   for i, s in enumerate(items) if runtime_markers(s)]
        if invalid:
            excluded.append({"template_id": filename.split("/")[0], "file": filename,
                             "reason": "Runtime-dependent builds are not valid reusable views for changing parameters.",
                             "statements": invalid, "eligible": False})
    manifest = json.loads((root / "enumeration/manifest-with-provenance.json").read_text())
    queries = []
    for owner, spec in manifest["templates"].items():
        baseline_path = root / spec["file"]
        baseline = baseline_path.read_text()
        alternatives = []
        for name in ("pathfold.cypher", "pathfold_simplified.cypher", "full_param.cypher"):
            path = root / owner / name
            if not path.is_file():
                continue
            sql = path.read_text()
            alternatives.append({"file": owner + "/" + name,
                                 "text_identical_to_baseline": signature(sql) == signature(baseline),
                                 "requires_explicit_parameter_binding": True,
                                 "sha256": hashlib.sha256(sql.encode()).hexdigest()})
        queries.append({"template_id": owner, "baseline_file": spec["file"],
                        "parameter_spec": spec, "manual_candidate_ids": [c["id"] for c in candidates if owner in c["owners"]],
                        "query_files": alternatives, "semantic_notes": RISKS.get(owner, []),
                        "comparison_status": "pending_actual_validation",
                        "computation_sources": spec.get("computation_sources", [])})
    return {
        "format": "manual_index_catalog_v1", "template_root": str(root.resolve()),
        "parameter_policy": "runtime_independent", "candidates": candidates,
        "excluded_runtime_dependent": excluded, "queries": queries,
        "source_files": {name: hashlib.sha256(text.encode()).hexdigest() for name, text in sorted(files.items())},
        "summary": {"parameter_independent_build_units": len(candidates), "excluded_templates": [x["template_id"] for x in excluded],
                    "manual_index_files": len([x for x in files if x.endswith("/index.cypher")]),
                    "static_schema_statements": len(parsed["static_index_schema.cypher"]),
                    "static_build_statements": len(parsed["all_static_indexes.cypher"])},
        "comparison_protocol": {
            "data": "Use the same immutable bi_sf1 snapshot and independent owned clones. Source database writes are forbidden.",
            "workload": "Same arrival frequencies, all 128 training combinations/template and disjoint 32 holdout combinations/template; freeze selection before holdout.",
            "budget": "Measure selected-set incremental allocated data bytes after checkpoint/close against a fresh identical source clone; retain total and per-file deltas, reject negative deltas as standalone index sizes.",
            "shared_storage": "Charge each physical object once; include dependency closure. Standalone marginal sizes can be nonadditive because of allocation granularity and catalog pages.",
            "native_vs_rows": "Native FILL and tuple-row/reference materializations are different physical backends. Report separate curves, and add matched-backend controls before attributing a difference to selection quality.",
            "execution": "Same engine binary/libraries, threads, warmup, parameter order, timeout and cache protocol. Randomize/interleave baseline and indexed runs; exclude all build/maintenance times from the objective.",
            "correctness": "Typed schema and exact ordered/bag result signatures must match; additionally validate nonempty results, OPTIONAL/NULL, missing paths and temporal boundaries. Errors/timeouts remain unknown, never zero cost.",
            "selection": "Give manual and generated pools the same selector, storage accounting, plan search budget and training measurements. Report the best budget-feasible manual subset, not only all-or-nothing manual indexes.",
            "producer_consumer": "BI15/19/20 compare complete declared producer+consumer pipelines or a separately named already-precomputed consumer-only track; never silently mix contracts.",
            "deployment": "Retest each selected subset on a fresh clone; coexisting all-index measurements do not establish the selected catalog's behavior.",
        },
        "known_stale_benchmark": "benchmark_all_bi_global_index_build.py hard-codes 18 schema/build statements and 8 BI14 FILLs; actual sources have 21 schema, 15 static builds, and 4 BI14 FILLs. Do not use its old positional mappings.",
    }


def report(catalog):
    lines = ["# Manual index benchmark catalog", "", "A static catalog of parameter-independent manual designs; it does not yet show a successful build or a measured benefit. The original templates are unchanged.", "",
             f"{len(catalog['candidates'])} distinct build units. Definitions that depend on runtime parameters are kept as history records and do not enter the formal comparison pool.", "",
             "| Build unit | Physical target | Linked templates | Build dependencies |", "|---|---|---|---|"]
    for c in catalog["candidates"]:
        lines.append("| " + " | ".join([c["id"], c["table"] + "(" + ", ".join(c["properties"]) + ")", ", ".join(c["owners"]), ", ".join(c["build_dependencies"]) or "none"]) + " |")
    lines += ["", "Manual templates excluded for runtime parameters: " + ", ".join(x["template_id"] for x in catalog["excluded_runtime_dependent"]) + ".", "",
              "## Three experimental representations", "",
              "- **native-original**: build-all-native.cypher uses the native manual carriers and applies the semantic corrections recorded explicitly in the catalog. Count columns keep the DEFAULT 0 of the shared static schema. Before running the script, confirm that these fields hold no old data in the target clone.",
              "- **normalized-native**: native-enumeration.json / native-prepared-plans.json. Calls native_realizations/render_candidate together with the automatic candidates; properties get a separate presence field, two-key definitions create derived edges per actual label, and reads are explicit. All new fields, branches and auxiliary structures count toward space.",
              "- **matched-row**: row-enumeration.json / row-prepared-plans.json. Calls row_realizations together with the automatic candidates, with the same tuple-row/reference storage and explicit reads.",
              "",
              "The last two representations inline the ROOT_POST build dependency into the source queries, read materialized content with identical results, and drop the requirement to keep build-only inputs; they cannot inherit the space or performance conclusions of native-original. The weight-consuming execution contract of BI15/19/20 still needs full producer+consumer support, so no explicit budget plans are output for these three yet.",
              "",
              "The new catalog keeps 17 build units and records two manual reference corrections. PERSON.countryName gets a countryName_present BOOL field written by the same FILL; missing paths stay false, and every property read in BI10/11/13 explicitly checks true; the original countryName default of an empty string cannot distinguish a missing path from a real empty country name. The final BI15 weight now uses the original normalized producer, keeping the OPTIONAL reply/root/forum eligibility and zero defaults instead of the shared reply counts; the shared count definitions of BI14/19 are unchanged. semantic_corrections keeps the full original FILL, the definition hash, the source file hash and the original dependencies or schema; the historical source files are unmodified. The new presence fields count toward storage.",
              "The budget plans keep the original complete manual rewrites and also enumerate all 3 non-empty replacement subsets of the two aggregation stages of BI5 and all 15 non-empty replacement subsets of the four interaction stages of BI14. Unreplaced stages keep the original online OPTIONAL/aggregation; replaced stages SUM the materialized count of each input row at the original grouping boundary. requires deduplicates physical objects and read_use_count records reads separately; for example, replacing the four BI14 stages one by one needs 4 shared physical objects and 8 reads, while the original complete fused plan needs 4 objects and 4 reads.",
              "",
              "The semantic_check of each plan stays pending; certification by typed rows/schema/result agreement per parameter instance happens only after an actual run. tests/unittest/test_manual_index_catalog.py validates on independent small databases: BI3 multi-label DISTINCT, BI4 zero counts and cross-forum totals, BI5/6 multi-parameter zero rows/duplicate paths, BI11 non-zero triangles and time boundaries, and BI14 two-direction interactions; these tests prove neither SF1 performance nor correctness for all parameters.",
              "", "## Query semantics and actual use", ""]
    for q in catalog["queries"]:
        if q["semantic_notes"]:
            lines.append("- **" + q["template_id"] + "**: " + " ".join(q["semantic_notes"]))
    lines += ["", "## Fair comparison conventions", ""]
    for key, value in catalog["comparison_protocol"].items():
        lines.append("- **" + key + "**: " + value)
    lines += ["", "## Known stale scripts", "", catalog["known_stale_benchmark"], ""]
    return "\n".join(lines)


ROW_KEYS = {
    "person_country": [("person", ["PERSON"])],
    "root_post": [("message", ["COMMENT", "POST"]), ("post", ["POST"])],
    "forum_tagclass_count": [("forum", ["FORUM"]), ("tagClass", ["TAGCLASS"])],
    "forum_person_message_count": [("forum", ["FORUM"]), ("person", ["PERSON"])],
    "comment_like_count": [("message", ["COMMENT"])],
    "comment_reply_count": [("message", ["COMMENT"])],
    "post_like_count": [("message", ["POST"])],
    "post_reply_count": [("message", ["POST"])],
    "person_like_count": [("person2", ["PERSON"])],
    "knows_reply_fwd": [("pA", ["PERSON"]), ("pB", ["PERSON"])],
    "knows_reply_rev": [("pA", ["PERSON"]), ("pB", ["PERSON"])],
    "knows_like_fwd": [("pA", ["PERSON"]), ("pB", ["PERSON"])],
    "knows_like_rev": [("pA", ["PERSON"]), ("pB", ["PERSON"])],
    "root_forum": [("message", ["COMMENT", "POST"]), ("forum", ["FORUM"])],
}


def projection_columns(text):
    """Split a RETURN list without splitting commas in aggregate expressions."""
    pieces, piece, depth = [], [], 0
    for kind, value in cypher_tokens(text):
        if kind not in ("quoted", "comment") and value in ("(", "[", "{"):
            depth += 1
        if kind not in ("quoted", "comment") and value in (")", "]", "}"):
            depth -= 1
        if value == "," and depth == 0:
            pieces.append("".join(piece).strip())
            piece = []
        else:
            piece.append(value)
    pieces.append("".join(piece).strip())
    return pieces


def row_candidate(unit):
    """Re-express the manual definition with typed graph keys for the row backend.

    ROOT_POST build dependencies are inlined; the persisted row has the same
    logical contents. Weight properties are deliberately not translated because
    WSHORTEST's physical edge-weight access is a different backend contract.
    """
    name, build = unit["name"], unit["build_statement"]
    keys = ROW_KEYS[name]
    match = re.match(r"FILL\s+\w+\s*\([^)]*\)\s+FROM\s*\((.*)\)\s*$", build, re.I | re.S)
    if not match:
        raise ValueError("Unsupported manual FILL shape: " + name)
    source = match.group(1).strip()
    source = source.replace("[:ROOT_POST]", "[:REPLYOF*0..]")
    matches = list(re.finditer(r"\bRETURN\s+", source, re.I))
    if not matches:
        raise ValueError("Missing manual projection: " + name)
    final = matches[-1]
    prefix, projection = source[:final.start()], source[final.end():]
    distinct = bool(re.match(r"DISTINCT\s+", projection, re.I))
    projection = re.sub(r"^DISTINCT\s+", "", projection, flags=re.I)
    columns = projection_columns(projection)
    if validated_presence_property(unit):
        columns = columns[:-1]
    result = []
    for index, (var, labels) in enumerate(keys):
        if signature(columns[index]) != signature(var + ".id"):
            raise ValueError("Manual graph-key projection drift: " + name + ": " + columns[index])
        result.append(var + " AS key_" + str(index))
    values = columns[len(keys):]
    for index, value in enumerate(values):
        value = re.sub(r"\s+AS\s+\w+\s*$", "", value, flags=re.I)
        result.append(value + " AS value_" + str(index))
    source = prefix + "RETURN " + ("DISTINCT " if distinct else "") + ", ".join(result)
    if runtime_markers(source):
        raise ValueError("Runtime parameter in row source: " + name)
    types = ["STRING"] if name == "person_country" else ["INT64"] * len(values)
    return {
        "id": unit["id"], "definition_key": "manual/" + unit["definition_sha256"],
        "logical_definition_key": "manual/" + unit["definition_sha256"],
        "source_query": source, "keys": ["key_" + str(i) for i in range(len(keys))],
        "nodes": [{"binding": "key_" + str(i), "labels": labels, "primary_key": "id", "primary_key_type": "INT64"}
                  for i, (_, labels) in enumerate(keys)],
        "columns": [{"binding": "value_" + str(i), "type": typ} for i, typ in enumerate(types)],
        "storage": {"kind": "manual_native_definition", "table": unit["table"], "properties": unit["properties"]},
        "manual_provenance": {"id": unit["id"], "origins": unit["origins"],
                              "semantic_corrections": copy.deepcopy(unit.get("semantic_corrections", [])),
                              "normalization": "Typed graph keys; ROOT_POST dependency inlined as REPLYOF*0..."},
        "requires": [], "conflicts": [],
    }


def replace_exact(text, old, new, count=1):
    if text.count(old) != count:
        raise ValueError("Manual query source drift: expected " + str(count) + " occurrence(s) of " + old)
    return text.replace(old, new)


def native_manual_candidate(candidate, constraints):
    """Attach the same checked presence/functional contracts as native views.

    The row oracle deliberately needs only typed output columns. Native FILL
    additionally needs a proved positive COUNT or an explicit functional
    declaration; neither follows from the manual candidate's name alone.
    """
    if __package__:
        from .index_native_functional_projection import functional_projection_realization
        from .rewrite_index_query import query_stages, tokens
    else:
        from index_native_functional_projection import functional_projection_realization
        from rewrite_index_query import query_stages, tokens
    candidate = copy.deepcopy(candidate)
    candidate['manual_original_storage'] = candidate['storage']
    if len(candidate['keys']) == 1:
        candidate['storage'] = {'kind': 'vertex'}
    elif candidate['id'].startswith('M-knows_'):
        candidate['storage'] = {'kind': 'edge', 'relationship_type': 'KNOWS'}
    else:
        candidate['storage'] = {'kind': 'derived_edge'}
    candidate['definition_key'] += '|native:checked_presence_v1'
    if candidate['id'] == 'M-person_country':
        expected = ('MATCH (person:PERSON)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country:PLACE) '
                    'RETURN person AS key_0, country.name AS value_0')
        if signature(candidate['source_query']) != signature(expected):
            raise ValueError('Manual country functional source drift')
        # Name the original anonymous city and relationships so the shared
        # functional proof can check the complete typed path after binding.
        candidate.update(kind=0, keys=['person'], nodes=[
            {'binding': name, 'labels': [label], 'primary_key': 'id', 'primary_key_type': 'INT64'}
            for name, label in [('person', 'PERSON'), ('manualCity', 'PLACE'), ('country', 'PLACE')]])
        candidate['columns'] = [{'binding': 'value_0', 'kind': 0, 'type': 'STRING',
            'expression': {'kind': 2, 'binding': 'country', 'name': 'name', 'type': 'STRING'}}]
        candidate['source_query'] = (
            'MATCH (person:PERSON)-[manualLocation:ISLOCATEDIN]->(manualCity:PLACE), '
            '(manualCity:PLACE)-[manualCountry:ISPARTOF]->(country:PLACE) '
            'RETURN person AS key_0, country.name AS value_0')
        _, proof = functional_projection_realization(candidate, constraints)
        if proof is None:
            raise ValueError('Native manual country projection requires explicit source functional constraints')
        candidate['manual_provenance']['native_functional_contract'] = proof['declared_functional_contract']
    elif len(candidate['keys']) == 1:
        final = query_stages(candidate['source_query'])[-1]
        first = tokens(final['items'][len(candidate['keys'])]['expression'])
        if not first or first[0]['normalized'] != ('function', 'COUNT'):
            raise ValueError('Unsupported native manual node aggregate')
        # count_presence independently verifies mandatory graph arguments and
        # the grouping boundary before omitting an explicit Boolean marker.
        candidate['kind'] = 1
    return candidate


def make_row_workload(shared_enumeration, catalog=None, *, backend="rows"):
    """Return a manual enumeration and explicit plans for the common row backend.

    Plans are proposals, never correctness certificates. The runtime collector
    must validate complete typed results separately for every parameter instance.
    """
    if __package__:
        from .measure_index_runtime import BACKEND, row_realizations
        from .rewrite_index_query import query_stages, replace_tokens, signature as token_signature
    else:
        from measure_index_runtime import BACKEND, row_realizations
        from rewrite_index_query import query_stages, replace_tokens, signature as token_signature
    catalog = catalog or make_catalog()
    enumeration = {"format_version": shared_enumeration.get("format_version", 1),
                   "input": copy.deepcopy(shared_enumeration["input"]),
                   "candidates": [row_candidate(c) for c in catalog["candidates"] if c["name"] in ROW_KEYS],
                   "uses": [], "query_parts": [], "validation": {"parameter_independence": "runtime_independent"},
                   "manual_catalog": {"format": catalog["format"], "source_files": catalog["source_files"]}}
    if backend == "native":
        if __package__:
            from .index_native_materialization import BACKEND as NATIVE_BACKEND, native_realizations
        else:
            from index_native_materialization import BACKEND as NATIVE_BACKEND, native_realizations
        enumeration['candidates'] = [native_manual_candidate(candidate,
            enumeration['input'].get('constraints', {})) for candidate in enumeration['candidates']]
        keys = {label: ("id", "INT64") for c in enumeration["candidates"] for n in c["nodes"] for label in n["labels"]}
        physical, accesses, builds, rejected = native_realizations(enumeration, keys)
        if rejected:
            raise ValueError("Cannot render native manual definitions: " + repr(rejected))
        actual_backend = NATIVE_BACKEND
    elif backend == "rows":
        physical, accesses = row_realizations(enumeration)
        builds, actual_backend = {}, BACKEND
    else:
        raise ValueError("Unknown manual backend: " + backend)
    jobs, plans, status = [], [], {}
    native_replacements = {}

    def view(name, variable, endpoints, predicate="", *, optional_bound=False):
        a = accesses["M-" + name + "-" + backend]
        if backend == "native":
            endpoint_names = [re.match(r"[A-Za-z_][A-Za-z0-9_]*", e).group(0) for e in endpoints]
            carrier = endpoint_names[0] if a["native_kind"] == "vertex" else variable
            for i, prop in enumerate(a["value_properties"]):
                native_replacements[variable + ".value_" + str(i)] = carrier + ".`" + prop + "`"
            if a["native_kind"] == "vertex":
                if __package__:
                    from .index_native_presence import presence_condition
                else:
                    from index_native_presence import presence_condition
                presence = presence_condition(a, carrier)
                native_replacements[variable + " IS NULL"] = "(CASE WHEN " + presence + " THEN false ELSE true END)"
                native_replacements[variable + " IS NOT NULL"] = "(" + presence + ")"
                marker = a['presence_property']
                if not marker and not optional_bound:
                    raise ValueError('COUNT-presence manual node lookup requires an already bound optional key')
                fields = ["`" + marker + "`:true"] if marker else []
                if predicate:
                    parameter = re.fullmatch(r"\{value_0:(\$[A-Za-z_][A-Za-z0-9_]*)\}", predicate)
                    if not parameter:
                        raise ValueError("Unexpected manual native value predicate: " + predicate)
                    fields.append("`" + a["value_properties"][0] + "`:" + parameter.group(1))
                return "(" + endpoints[0] + (" {" + ",".join(fields) + "}" if fields else "") + ")"
            presence = " {`" + a["presence_property"] + "`:true}" if a["presence_property"] else ""
            relations = "|".join("`" + rel + "`" for rel in a["relationship_types"])
            return "(" + endpoints[0] + ")-[" + variable + ":" + relations + presence + "]->(" + endpoints[1] + ")"
        middle = "(" + variable + ":`" + a["row_label"] + "`" + (" " + predicate if predicate else "") + ")"
        patterns = [middle + "-[:`" + relation + "`]->(" + endpoint + ")"
                    for relation, endpoint in zip(a["key_relationship_types"], endpoints)]
        return ", ".join(patterns)

    def optional_bound_view(name, variable, endpoints):
        """Read optional summaries whose endpoint nodes are already bound.

        Native vertex summaries are attributes of the existing node. Register
        the presence/value substitutions, then read those attributes directly:
        an extra OPTIONAL node match neither introduces a binding nor supplies
        missing-row semantics. The callers' presence CASE supplies that logic.
        Row stores and edge summaries still require their actual lookup.
        """
        pattern = view(name, variable, endpoints, optional_bound=True)
        if backend == "native" and accesses["M-" + name + "-native"]["native_kind"] == "vertex":
            return ""
        return "OPTIONAL MATCH " + pattern

    def add(query, suffix, text, views, notes=(), read_use_count=None, replaced_stages=None):
        qid = query["id"]
        pid = "manual-" + backend + ":" + qid + ":" + suffix
        view_reads = len(views)
        views = list(dict.fromkeys(views))
        ids = ["M-" + name + "-" + backend for name in views]
        if backend == "native":
            for old, new in sorted(native_replacements.items(), key=lambda item: -len(item[0])):
                text = text.replace(old, new)
        jobs.append({"id": pid, "cypher": text, "source_query_ids": [qid]})
        plans.append({"id": pid, "query_id": qid, "requires": ids, "explicit_views": ids,
                      "read_use_count": view_reads if read_use_count is None else read_use_count,
                      "semantic_check": "requires_complete_query_execution_equality",
                      "evidence": {"components": [{"owner": qid, "job_id": pid}],
                                   "origin": "manual_index_catalog", "required_contracts": list(notes)}})
        if replaced_stages is not None:
            plans[-1]["evidence"]["replaced_aggregate_stages"] = list(replaced_stages)
            plans[-1]["evidence"]["unselected_stages"] = "Original matching, grouping and projection boundaries retained verbatim"
        # This declares query-to-candidate association for the evaluation API;
        # it is not an enumerator proof or an execution-equivalence assertion.
        logical = {c["id"]: c for c in enumeration["candidates"]}
        logical_ids = ["M-" + name for name in views]
        enumeration["uses"].append({"source": qid + "/manual-proposal/" + suffix,
                                    "candidate_ids": logical_ids,
                                    "definitions": [logical[cid]["definition_key"] for cid in logical_ids],
                                    "usage_evidence": "manual_complete_query_association_only",
                                    "requires_computation_sources": []})
        status[qid]["proposed"] += 1

    def add_stagewise_subsets(query, specs, notes):
        """Expose every nonempty subset of the declared local COUNT stages.

        Each summary is read once per upstream row and summed at the original
        grouping boundary. This preserves duplicate upstream witnesses rather
        than silently replacing the whole pipeline by a finer-grained lookup.
        Repeated reads of one physical unit are charged only once in requires.
        """
        sql, replacements = query["cypher"], {}
        stages = query_stages(sql)
        for spec in specs:
            stage = stages[spec["stage"]]
            reading = sql[stage["begin"]:stage["projection"]]
            optional = reading.find("OPTIONAL MATCH")
            if (optional < 0 or stage["distinct"] or
                    token_signature(reading[optional:]) != token_signature(spec["match"])):
                raise ValueError("Manual stage matching boundary drift: " + query["id"])
            items = [item for item in stage["items"]
                     if token_signature(item["expression"]) == token_signature(spec["count"])]
            if len(items) != 1:
                raise ValueError("Manual stage aggregate drift: " + query["id"])
            projection = replace_tokens(sql[stage["projection"]:stage["tail"]],
                {token_signature(spec["count"]): "sum(" + spec["value"] + ")"})
            lookups = "\n".join(lookup for name, variable in zip(spec["views"], spec["variables"])
                                if (lookup := optional_bound_view(name, variable, spec["endpoints"])))
            replacements[spec["stage"]] = reading[:optional] + spec.get("prepare", "") + lookups + "\n" + projection + "\n"
        for mask in range(1, 1 << len(specs)):
            selected = [spec for bit, spec in enumerate(specs) if mask & (1 << bit)]
            text = sql
            for spec in reversed(selected):
                stage = stages[spec["stage"]]
                text = text[:stage["begin"]] + replacements[spec["stage"]] + text[stage["tail"]:]
            positions = [spec["stage"] for spec in selected]
            add(query, "stage-counts-" + "-".join(map(str, positions)), text,
                [name for spec in selected for name in spec["views"]], notes,
                replaced_stages=positions)

    for query in enumeration["input"]["queries"]:
        if query.get("role") == "computation_source":
            continue
        owner = query.get("templates", [query["id"].split("-")[0]])[0]
        sql = query["cypher"]
        native_replacements.clear()
        status[query["id"]] = {"template": owner, "proposed": 0, "truncated": False}
        if owner == "bi3":
            summary = ("MATCH (:PLACE {name: $country})<-[:ISPARTOF]-(:PLACE)<-[:ISLOCATEDIN]-(person:PERSON)"
                       "<-[:HASMODERATOR]-(forum:FORUM)\nMATCH " +
                       view("forum_tagclass_count", "manualSummary", ["forum", "tagClass:TAGCLASS {name:$tagClass}"]) +
                       "\nRETURN forum.id, forum.title, forum.creationDate, person.id, manualSummary.value_0 AS messageCount\n"
                       "ORDER BY messageCount DESC, forum.id ASC LIMIT 20")
            add(query, "forum-tagclass", summary, ["forum_tagclass_count"], ["unique TAGCLASS.name", "unique reply-root and forum containment"])
            combined = replace_exact(summary,
                "MATCH (:PLACE {name: $country})<-[:ISPARTOF]-(:PLACE)<-[:ISLOCATEDIN]-(person:PERSON)<-[:HASMODERATOR]-(forum:FORUM)",
                "MATCH " + view("person_country", "manualCountry", ["person:PERSON"], "{value_0:$country}") +
                "\nMATCH (person)<-[:HASMODERATOR]-(forum:FORUM)")
            add(query, "country-and-forum-tagclass", combined, ["person_country", "forum_tagclass_count"],
                ["functional person-city-country", "unique TAGCLASS.name", "unique reply-root and forum containment"])
        elif owner == "bi4":
            prefix = sql.split("OPTIONAL MATCH", 1)[0]
            tail = sql[sql.index("RETURN"):]
            tail = replace_exact(tail, "count(DISTINCT message)", "sum(CASE WHEN manualCount IS NULL THEN 0 ELSE manualCount.value_0 END)")
            rewritten = prefix + "WITH DISTINCT topForum,person\nOPTIONAL MATCH " + view("forum_person_message_count", "manualCount", ["topForum", "person"]) + "\n" + tail
            add(query, "forum-person-message-count", rewritten, ["forum_person_message_count"],
                ["unique root post/forum for each message", "each message has one creator"])
        elif owner == "bi5":
            first = sql.split("OPTIONAL MATCH", 1)[0]
            names = ["comment_like_count", "post_like_count", "comment_reply_count", "post_reply_count"]
            variables = ["manualCL", "manualPL", "manualCR", "manualPR"]
            lookups = "\n".join(lookup for name, var in zip(names, variables)
                                if (lookup := optional_bound_view(name, var, ["message"])))
            rewritten = first + lookups + "\nWITH person,count(message) AS messageCount," + \
                "sum(CASE WHEN manualCL IS NOT NULL THEN manualCL.value_0 WHEN manualPL IS NOT NULL THEN manualPL.value_0 ELSE 0 END) AS likeCount," + \
                "sum(CASE WHEN manualCR IS NOT NULL THEN manualCR.value_0 WHEN manualPR IS NOT NULL THEN manualPR.value_0 ELSE 0 END) AS replyCount\n" + sql[sql.index("RETURN"):]
            add(query, "message-counts", rewritten, names, ["each manual source groups by unique message identity"])
            add_stagewise_subsets(query, [
                {"stage": 0, "views": names[:2], "variables": variables[:2], "endpoints": ["message"],
                 "match": "OPTIONAL MATCH (message)<-[:LIKES]-(liker:PERSON)", "count": "count(liker)",
                 "value": "CASE WHEN manualCL IS NOT NULL THEN manualCL.value_0 WHEN manualPL IS NOT NULL THEN manualPL.value_0 ELSE 0 END"},
                {"stage": 1, "views": names[2:], "variables": variables[2:], "endpoints": ["message"],
                 "match": "OPTIONAL MATCH (message)<-[:REPLYOF]-(reply:COMMENT)", "count": "count(reply)",
                 "value": "CASE WHEN manualCR IS NOT NULL THEN manualCR.value_0 WHEN manualPR IS NOT NULL THEN manualPR.value_0 ELSE 0 END"},
            ], ["each manual source groups by unique message identity",
                "SUM restores each original COUNT at its original grouping boundary"])
        elif owner == "bi6":
            prefix = sql.split("OPTIONAL MATCH (person2)", 1)[0]
            rewritten = prefix + "WITH DISTINCT person1,person2\n" + \
                optional_bound_view("person_like_count", "manualLikes", ["person2"]) + \
                "\nRETURN person1.id,sum(CASE WHEN manualLikes IS NULL THEN 0 ELSE manualLikes.value_0 END) AS authorityScore\n" + \
                "ORDER BY authorityScore DESC, person1.id ASC LIMIT 100"
            add(query, "person-like-count", rewritten, ["person_like_count"],
                ["each message has one creator", "DISTINCT person1/person2 before summing likes", "count(DISTINCT like) compared per parameter"])
        elif owner == "bi9":
            rewritten = replace_exact(sql,
                "MATCH (person:PERSON)<-[:HASCREATOR]-(post:POST)<-[:REPLYOF*0..]-(reply:COMMENT:POST)",
                "MATCH (person:PERSON)<-[:HASCREATOR]-(post:POST)\nMATCH " + view("root_post", "manualRoot", ["reply:COMMENT:POST", "post"]))
            add(query, "root-post", rewritten, ["root_post"], ["root-post endpoint relation preserves DISTINCT reply/post counts"])
        elif owner == "bi10":
            rewritten = replace_exact(sql, "(expertCandidatePerson)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country:PLACE)",
                                      view("person_country", "manualCountry", ["expertCandidatePerson"]))
            rewritten = replace_exact(rewritten, "country.name", "manualCountry.value_0")
            add(query, "person-country", rewritten, ["person_country"], ["functional person-city-country", "unchanged shortest path and runtime bounds"])
        elif owner == "bi11":
            rewritten = sql
            for var, number in (("a", 1), ("b", 2), ("c", 3)):
                pattern = r"\(" + var + r"(?::PERSON)?\)-\[:ISLOCATEDIN\]->\(:PLACE\)-\[:ISPARTOF\]->\(country" + str(number) + r":PLACE\s*\{name\s*:\s*\$country\}\)"
                rewritten, count = re.subn(pattern, view("person_country", "manualCountry" + str(number), [var + ":PERSON"], "{value_0:$country}"), rewritten)
                if count != 1:
                    raise ValueError("BI11 manual country rewrite drift")
            add(query, "person-country", rewritten, ["person_country"], ["functional person-city-country", "all three inclusive temporal bounds preserved"], read_use_count=3)
        elif owner == "bi13":
            rewritten = replace_exact(sql, "(country:PLACE)<-[:ISPARTOF]-(:PLACE)<-[:ISLOCATEDIN]-(zombie:PERSON)",
                                      view("person_country", "manualCountry", ["zombie:PERSON"]))
            rewritten = replace_exact(rewritten, "country.name", "manualCountry.value_0")
            add(query, "person-country", rewritten, ["person_country"], ["functional person-city-country", "unchanged OPTIONAL/NULL and temporal expressions"])
        elif owner == "bi14a":
            prefix = sql.split("OPTIONAL MATCH", 1)[0]
            names = ["knows_reply_fwd", "knows_reply_rev", "knows_like_fwd", "knows_like_rev"]
            variables = ["manualRF", "manualRR", "manualLF", "manualLR"]
            lookup = "\n".join("OPTIONAL MATCH " + view(name, var, ["manualA", "manualB"])
                                for name, var in zip(names, variables))
            rewritten = prefix + "WITH person1,person2,city1,knows,START_NODE(knows) AS manualA,END_NODE(knows) AS manualB\n" + lookup + \
                "\nWITH person1,person2,city1," + \
                "CASE WHEN START_NODE(knows)=person1 THEN CASE WHEN manualRF IS NULL THEN 0 ELSE manualRF.value_0 END ELSE CASE WHEN manualRR IS NULL THEN 0 ELSE manualRR.value_0 END END AS c1," + \
                "CASE WHEN START_NODE(knows)=person1 THEN CASE WHEN manualRR IS NULL THEN 0 ELSE manualRR.value_2 END ELSE CASE WHEN manualRF IS NULL THEN 0 ELSE manualRF.value_2 END END AS c2," + \
                "CASE WHEN START_NODE(knows)=person1 THEN CASE WHEN manualLF IS NULL THEN 0 ELSE manualLF.value_0 END ELSE CASE WHEN manualLR IS NULL THEN 0 ELSE manualLR.value_0 END END AS c3," + \
                "CASE WHEN START_NODE(knows)=person1 THEN CASE WHEN manualLR IS NULL THEN 0 ELSE manualLR.value_1 END ELSE CASE WHEN manualLF IS NULL THEN 0 ELSE manualLF.value_1 END END AS c4\n" + \
                "WITH person1,person2,city1,CASE WHEN c1=0 THEN 0 ELSE 4 END + CASE WHEN c2=0 THEN 0 ELSE 1 END + " + \
                "CASE WHEN c3=0 THEN 0 ELSE 10 END + CASE WHEN c4=0 THEN 0 ELSE 1 END AS score\n" + \
                sql[sql.index("ORDER BY city1.name"):]
            add(query, "knows-interactions", rewritten, names,
                ["unique directed KNOWS endpoint pair", "preserve orientation via START_NODE/END_NODE", "missing grouped counts coalesce to zero"])
            counts = [
                (0, "count(c)", "OPTIONAL MATCH (person1)<-[:HASCREATOR]-(c:COMMENT)-[:REPLYOF]->(:POST:COMMENT)-[:HASCREATOR]->(person2)",
                 names[:2], variables[:2], "manualRF", 0, "manualRR", 0),
                (2, "count(m)", "OPTIONAL MATCH (person1)<-[:HASCREATOR]-(m:COMMENT:POST)<-[:REPLYOF]-(:COMMENT)-[:HASCREATOR]->(person2)",
                 names[:2], variables[:2], "manualRR", 2, "manualRF", 2),
                (4, "count(m)", "OPTIONAL MATCH (person1)-[:LIKES]->(m:POST:COMMENT)-[:HASCREATOR]->(person2)",
                 names[2:], variables[2:], "manualLF", 0, "manualLR", 0),
                (6, "count(m)", "OPTIONAL MATCH (person1)<-[:HASCREATOR]-(m:POST:COMMENT)<-[:LIKES]-(person2)",
                 names[2:], variables[2:], "manualLR", 1, "manualLF", 1),
            ]
            specs = []
            for ordinal, (stage, count, match, units, aliases, forward, fcol, reverse, rcol) in enumerate(counts):
                incoming = ["person1", "person2", "city1", "knows"] + ["s" + str(i) for i in range(1, ordinal + 1)]
                specs.append({"stage": stage, "views": units, "variables": aliases,
                    "endpoints": ["manualA", "manualB"], "match": match, "count": count,
                    "prepare": "WITH " + ",".join(incoming) + ",START_NODE(knows) AS manualA,END_NODE(knows) AS manualB\n",
                    "value": "CASE WHEN START_NODE(knows)=person1 THEN CASE WHEN " + forward + " IS NULL THEN 0 ELSE " + forward + ".value_" + str(fcol) +
                             " END ELSE CASE WHEN " + reverse + " IS NULL THEN 0 ELSE " + reverse + ".value_" + str(rcol) + " END END"})
            add_stagewise_subsets(query, specs,
                ["unique directed KNOWS endpoint pair", "preserve orientation via START_NODE/END_NODE",
                 "SUM restores original COUNT and all unselected OPTIONAL stages remain online"])
        elif owner == "bi17":
            rewritten = sql
            for number in (1, 2):
                old = "(message" + str(number) + ")-[:REPLYOF*0..4294967295]->(post" + str(number) + ":POST)<-[:CONTAINEROF]-(forum" + str(number) + (":FORUM" if number == 2 else "") + ")"
                rewritten = replace_exact(rewritten, old, view("root_forum", "manualRoot" + str(number), ["message" + str(number), "forum" + str(number) + ":FORUM"]))
            add(query, "root-forum", rewritten, ["root_forum"], ["unique reply root/forum", "all DISTINCT and anti-membership clauses retained"], read_use_count=2)
    prepared = {"format": "manual_" + backend + "_complete_plans_v1", "jobs": jobs, "pending_plans": plans,
                "queries": status, "missing_baselines": [], "limits": {"manual_explicit_plans": True},
                "physical_backend": actual_backend,
                "validation": "unmeasured_proposals; validate every complete query instance before pricing",
                "excluded_row_translations": ["BI15/19/20 weight properties require a separate producer/native-edge-access contract"]}
    if backend == "native":
        enumeration["manual_normalization"] = {
            "track": "normalized-native", "original_track": "native-original",
            "differences": ["Independent physical names; proved positive COUNT supplies presence, otherwise an explicit Boolean is added and charged",
                            "Scalar country projection requires explicit source functionality declarations",
                            "ROOT_POST build dependencies inlined into the source expressions",
                            "Two-key endpoint views may split into concrete-label derived edge tables",
                            "Same render_candidate and native_realizations used by generated candidates"],
        }
        prepared["native_builds"] = builds
    return enumeration, prepared


def make_native_workload(shared_enumeration, catalog=None):
    return make_row_workload(shared_enumeration, catalog, backend="native")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template-root", type=Path, default=TEMPLATE_ROOT)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--enumeration", type=Path, help="Also emit matched row-backend candidates and explicit whole-query plans")
    args = parser.parse_args(argv)
    catalog = make_catalog(args.template_root)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n")
    (args.output / "build-all-native.cypher").write_text(build_script(catalog))
    (args.output / "drop-all-native.cypher").write_text(drop_script(catalog))
    (args.output / "report.md").write_text(report(catalog))
    query_dir = args.output / "queries"
    query_dir.mkdir(exist_ok=True)
    source = (args.template_root / "bi15a/baseline.cypher").read_text()
    # Preserve both endpoint MATCHes and OPTIONAL shortest path, including -1.0.
    fixed = source.replace("WSHORTEST(weight)", "WSHORTEST(bi15_weight)")
    if fixed == source:
        raise ValueError("BI15 baseline drift: weight lookup was not replaced")
    (query_dir / "bi15a-preserve-optional.cypher").write_text(fixed)
    if args.enumeration:
        manual_enum, prepared = make_row_workload(json.loads(args.enumeration.read_text()), catalog)
        (args.output / "row-enumeration.json").write_text(json.dumps(manual_enum, ensure_ascii=False, indent=2) + "\n")
        (args.output / "row-prepared-plans.json").write_text(json.dumps(prepared, ensure_ascii=False, indent=2) + "\n")
        native_enum, native_prepared = make_native_workload(json.loads(args.enumeration.read_text()), catalog)
        (args.output / "native-enumeration.json").write_text(json.dumps(native_enum, ensure_ascii=False, indent=2) + "\n")
        (args.output / "native-prepared-plans.json").write_text(json.dumps(native_prepared, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(catalog["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
