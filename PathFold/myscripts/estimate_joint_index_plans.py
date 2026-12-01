"""Construct and price complete multi-view query plans in two planning phases.

The cost oracle re-plans complete Cypher components. It never adds singleton
view savings. Only explicitly separate producer/consumer pipeline components
have their complete execution costs added together.
"""
import copy
import gc
import hashlib
import itertools
import json
import marshal
import multiprocessing
import os
from fractions import Fraction
from pathlib import Path

if not __package__:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from selection.coverage import summarize_coverage

if __package__:
    from .index_query_plan_combinations import enumerate_query_plans
    from .automatic_index_pipeline import materialized_source_consumer
else:
    from index_query_plan_combinations import enumerate_query_plans
    from automatic_index_pipeline import materialized_source_consumer


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:20]


def owner_of(use):
    return use["source"].rsplit("/", 2)[0]


def query_source_closure(queries, query_id):
    """Topological producer DAG, charging shared computations once per request."""
    ordered, visiting, visited = [], set(), set()

    def visit(source):
        if source in visiting:
            raise ValueError("Cyclic computation-source dependencies")
        if source in visited:
            return
        if source not in queries or queries[source].get("role") != "computation_source":
            raise ValueError("Unknown or non-source computation dependency: " + source)
        visiting.add(source)
        dependencies = set(queries[source].get("depends_on", [])) | set(
            queries[source].get("computation_source_query_ids", []))
        for dependency in sorted(dependencies):
            visit(dependency)
        visiting.remove(source)
        visited.add(source)
        ordered.append(source)

    for source in sorted(set(queries[query_id].get("computation_source_query_ids", []))):
        visit(source)
    return ordered


RETAINED_ONLINE_VERSION = 'retained_original_scalar_set_producers_v1'


def retained_online_components(queries, online_commands):
    """Validate an explicit original-SET ledger; never derive SET from SELECT.

    Source SELECTs remain candidate provenance.  The actual request ledger must
    name exactly the original online commands, in their declared order, followed
    by the unchanged consumer.  Pricing and the full-catalog maintenance gate
    are intentionally still pending after this purely syntactic preparation.
    """
    if online_commands is None:
        return {}, [], {}
    if not isinstance(online_commands, dict):
        raise ValueError('online_commands must map workload IDs to ordered original commands')
    from myscripts.enumerate_bi_history import cypher_tokens
    baselines, jobs, records = {}, {}, {}
    for qid, commands in sorted(online_commands.items()):
        query = queries.get(qid, {})
        pipeline = query.get('online_pipeline') or {}
        sequence = pipeline.get('execution_order', [])
        if (query.get('role') == 'computation_source' or not isinstance(commands, list)
                or not commands or pipeline.get('full_request_requires_online_updates') is not True
                or len(sequence) != len(commands) + 1):
            raise ValueError('Original online request provenance is missing: ' + qid)
        consumer = sequence[-1]
        if (consumer.get('role') != 'consumer' or consumer.get('cypher') != query.get('cypher')
                or consumer.get('sha256') != hashlib.sha256(query['cypher'].encode()).hexdigest()
                or consumer.get('parameter_types') or consumer.get('parameters')
                or query.get('parameter_types')):
            raise ValueError('Online request consumer must be the exact complete literal query: ' + qid)
        if any(kind == 'parameter' for kind, _ in cypher_tokens(query['cypher'])):
            raise ValueError('Online consumer contains an unresolved runtime parameter')
        sources = query_source_closure(queries, qid)
        source_by_name = {}
        for sid in sources:
            name = queries[sid].get('computation_source_id')
            if name in source_by_name or not isinstance(name, str) or not name:
                raise ValueError('Online source identities must be explicit and unique')
            source_by_name[name] = sid
        components, seen, source_order = [], set(), []
        for ordinal, (command, original) in enumerate(zip(commands, sequence[:-1])):
            if not isinstance(command, dict) or not isinstance(original, dict):
                raise ValueError('Original online commands require typed provenance records')
            cid, cypher = original.get('id'), original.get('cypher')
            if not isinstance(cid, str) or not cid or cid in seen or not isinstance(cypher, str):
                raise ValueError('Online producer identities and text must be complete and unique per request')
            if (original.get('role') != 'online_update_producer'
                    or any(command.get(field) != original.get(field) for field in ('id', 'cypher', 'sha256', 'writes', 'depends_on'))
                    or original.get('sha256') != hashlib.sha256(cypher.encode()).hexdigest()
                    or original.get('parameter_types') or original.get('parameters')
                    or command.get('parameter_types') or command.get('parameters')
                    or not original.get('writes') or not set(original.get('depends_on', [])) <= seen):
                raise ValueError('Original online SET command changed, is parameterized, or is out of dependency order: ' + qid)
            tokens = list(cypher_tokens(cypher))
            if (any(kind == 'parameter' for kind, _ in tokens)
                    or not any(kind == 'word' and text.upper() == 'SET' for kind, text in tokens)):
                raise ValueError('Online producer must preserve a fully literal SET command')
            sid = command.get('source_query_id', source_by_name.get(cid))
            if sources:
                if sid != source_by_name.get(cid):
                    raise ValueError('Online command does not match its computation source: ' + cid)
                declared = queries[sid].get('provenance', {}).get('declaration', {})
                if declared.get('sha256') != original['sha256']:
                    raise ValueError('Online command differs from the original source provenance: ' + cid)
                dependencies = set(queries[sid].get('depends_on', [])) | set(
                    queries[sid].get('computation_source_query_ids', []))
                if not dependencies <= set(source_order):
                    raise ValueError('Original SET order violates the declared source DAG')
                source_order.append(sid)
            seen.add(cid)
            jid = 'online-producer-' + digest([cypher, {}])
            job = {'id': jid, 'cypher': cypher, 'parameter_types': {},
                   'allow_property_updates': True, 'online_producer_sha256': original['sha256']}
            if jid in jobs and jobs[jid] != job:
                raise ValueError('Online producer job identity collision')
            jobs[jid] = job
            component = {'owner': qid, 'role': 'online_producer', 'job_id': jid,
                         'command_id': cid, 'command_sha256': original['sha256'], 'ordinal': ordinal}
            if sid is not None:
                component['source_query_id'] = sid
            components.append(component)
        if sources and (set(source_order) != set(sources) or len(source_order) != len(sources)):
            raise ValueError('Original SET commands do not cover the complete ordered source DAG: ' + qid)
        baselines[qid] = components + [{'owner': qid, 'role': 'consumer', 'job_id': 'baseline:' + qid}]
        records[qid] = {'version': RETAINED_ONLINE_VERSION, 'source_ids': sources,
                        'original_commands': copy.deepcopy(commands),
                        'producer_job_ids': [component['job_id'] for component in components],
                        'all_producers_retained_once_per_request': True,
                        'source_select_prices_used': False,
                        'maintenance_status': 'pending_estimator_full_catalog_dependency_check'}
    required = {qid for qid, query in queries.items() if query.get('online_pipeline')}
    if not required <= set(online_commands):
        raise ValueError('Explicit online command map omits a declared request')
    return baselines, list(jobs.values()), records


def virtual_catalog(schema, statistics, candidates, storage, key_labels, yaml_type):
    """One typed hypothetical row relation per physical candidate, reused by reads."""
    schema, statistics = copy.deepcopy(schema), copy.deepcopy(statistics)
    vertices, edges = schema["schema"]["vertex_types"], schema["schema"]["edge_types"]
    vid = max((v["type_id"] for v in vertices), default=-1) + 1
    eid = max((e["type_id"] for e in edges), default=-1) + 1
    accesses, rejected = {}, {}
    vertex_names = {vertex["type_name"] for vertex in vertices}
    edge_names = {edge["type_name"] for edge in edges}
    for cid, candidate in sorted(candidates.items()):
        if cid not in storage:
            rejected[cid] = "No source cardinality or storage estimate"
            continue
        try:
            labels = key_labels(candidate)
            if not labels or any(not domain for domain in labels):
                raise ValueError("Hypothetical access requires typed graph keys")
            suffix = digest(cid)
            row_label = "IVJ_ROW_" + suffix
            rows = max(1, int(storage[cid]["estimated_materialized_rows"]))
            props = [{"property_id": 0, "property_name": "id", "property_type": yaml_type("INT64")}]
            props.extend({"property_id": i + 1, "property_name": "value_" + str(i),
                          "property_type": yaml_type(column["type"])}
                         for i, column in enumerate(candidate["columns"]))
            refs = ["IVJ_REF_" + suffix + "_" + str(i) for i in range(len(labels))]
            if row_label in vertex_names or any(ref in edge_names for ref in refs):
                raise ValueError("Hypothetical relation namespace collides with an existing catalog type")
            vertex_names.add(row_label)
            edge_names.update(refs)
            vertices.append({"type_id": vid, "type_name": row_label, "properties": props,
                             "primary_keys": ["id"]})
            statistics["vertex_type_statistics"].append({"type_id": vid, "type_name": row_label, "count": rows})
            vid += 1
            for ref, domain in zip(refs, labels):
                edges.append({"type_id": eid, "type_name": ref, "properties": [],
                              "vertex_type_pair_relations": [
                                  {"source_vertex": row_label, "destination_vertex": label,
                                   "relation": "MANY_TO_ONE"} for label in domain]})
                quotient, remainder = divmod(rows, len(domain))
                statistics["edge_type_statistics"].append({"type_id": eid, "type_name": ref,
                    "vertex_type_pair_statistics": [
                        {"source_vertex": row_label, "destination_vertex": label,
                         "count": quotient + (i < remainder)} for i, label in enumerate(domain)]})
                eid += 1
            accesses[cid] = {"row_label": row_label, "key_relationship_types": refs,
                             "value_properties": ["value_" + str(i) for i in range(len(candidate["columns"]))]}
        except (ValueError, KeyError, TypeError) as error:
            rejected[cid] = str(error)
    statistics["total_vertex_count"] = sum(v["count"] for v in statistics["vertex_type_statistics"])
    statistics["total_edge_count"] = sum(p["count"] for e in statistics["edge_type_statistics"]
                                          for p in e["vertex_type_pair_statistics"])
    return schema, statistics, accesses, rejected


_PREPARE_QUERY = None


class _NotRendered:
    """A render that raised; the ordered pass renders (and raises) itself."""


# Fork workers share the parent's inputs copy-on-write; beyond this many the
# per-process memory growth outweighs further speedup.
MAX_WORKERS = int(os.environ.get('PATHFOLD_MAX_WORKERS', '48'))
QUERY_WORKERS = int(os.environ.get('PATHFOLD_QUERY_WORKERS', '12'))


def parallel_workers(workers, count):
    if workers is None:
        workers = min(count, os.cpu_count() or 1, MAX_WORKERS)
    if count < 2 or 'fork' not in multiprocessing.get_all_start_methods() or _PREPARE_QUERY is not None:
        return 1
    return max(1, min(workers, count))


def _prepare_in_worker(item):
    # Results are plain JSON-like data. marshal (format 4 keeps shared
    # references) decodes several times faster than pickle in the parent,
    # whose single thread otherwise dominates large transfers.
    index, args = item
    value = _PREPARE_QUERY(*args)
    try:
        return index, True, marshal.dumps(value, 4)
    except ValueError:
        return index, False, value


def map_queries(function, items, weights, workers=None):
    """Apply function to every item; results come back in input order.

    Forked workers inherit the read-only inputs without pickling them. Heavier
    queries are submitted first. With one worker the loop runs in-process.
    """
    global _PREPARE_QUERY
    workers = parallel_workers(workers, len(items))
    if workers <= 1:
        return [function(*item) for item in items]
    order = sorted(range(len(items)), key=lambda i: (-weights[i], i))
    results = [None] * len(items)
    _PREPARE_QUERY = function
    # Move the inherited heap out of the collector's reach: a child's cyclic
    # collection would otherwise touch every inherited object and copy the
    # parent's whole heap page by page. Collection does not change results.
    gc.freeze()
    try:
        with multiprocessing.get_context('fork').Pool(workers) as pool:
            for index, encoded, value in pool.imap_unordered(_prepare_in_worker,
                                                             [(i, items[i]) for i in order]):
                results[index] = marshal.loads(value) if encoded else value
    finally:
        _PREPARE_QUERY = None
        gc.unfreeze()
    return results


def prepare_joint_jobs(enumeration, candidates, accesses, query_estimates=None, *,
                       max_views=3, max_plans=256, max_combinations=8192, renderer=None,
                       baseline_plans=None, online_commands=None, workers=None):
    """Generate complete rewrites independently of their later cost estimates.

    With no query_estimates this is a semantic preparation pass: missing
    baselines remain explicitly unknown and every accepted plan stays pending.
    No zero-cost baseline is invented to enable generation or coverage audits.
    """
    planning_only = query_estimates is None
    query_estimates = {} if planning_only else query_estimates
    if renderer is None:
        if __package__:
            from .rewrite_index_query import render_query_variants
        else:
            from rewrite_index_query import render_query_variants
        renderer = render_query_variants
    queries = {q["id"]: q for q in enumeration["input"]["queries"]}
    baseline_components, online_producer_jobs, online_records = retained_online_components(queries, online_commands)
    by_owner, source_indices, use_by_index = {}, {}, {}
    for index, original in enumerate(enumeration.get("uses", [])):
        use = dict(original)
        reference = use.get("query_part_ref", use["source"])
        if not use.get("query_part") and reference in enumeration.get("query_parts", {}):
            use["query_part"] = enumeration["query_parts"][reference]
        # Keep indices outside the proof object so stable Usage hashes do not
        # depend on the incidental order of the enumeration JSON.
        source_indices[id(use)] = index
        use_by_index[index] = use
        by_owner.setdefault(owner_of(use), []).append(use)
    stages = {}
    for row in enumeration.get("coverage", []):
        stages.setdefault(row["source"].rsplit("/", 2)[0], set()).add(row["source"])
    # Every query is generated from read-only shared inputs into its own
    # containers; merging in sorted query order reproduces the sequential
    # dictionary order and last-assignment values exactly.
    def render_options(owner):
        options = {"stage_count": len(stages.get(owner, [])) or None}
        if baseline_plans is not None:
            options["output_columns"] = baseline_plans.get("baseline:" + owner, {}).get("columns")
        return options

    # Renders computed ahead of the ordered pass, keyed by owner and the
    # exact Usage order passed to the renderer. The renderer is pure, so a
    # looked-up result equals rendering at the original point.
    prerendered = {}

    def prepare_query(qid, query, collect=None):
        jobs, job_records, render_cache = {}, {}, {}
        diagnostic_jobs, unpriced_pipeline_proposals = {}, []
        out = {"qid": qid, "missing": None, "unpriced_query": None, "jobs": jobs,
               "job_records": job_records, "diagnostic_jobs": diagnostic_jobs,
               "unpriced_pipeline_proposals": unpriced_pipeline_proposals,
               "pending": None, "details": None}
        sources = query_source_closure(queries, qid)
        owners = sources + [qid]
        retained_online = qid in baseline_components
        missing = [owner for owner in ([qid] if retained_online else owners) if owner not in query_estimates]
        if missing:
            out["missing"] = missing
            if not sources and not planning_only:
                return out
        if sources or retained_online:
            out["unpriced_query"] = {
                'source_ids': sources,
                'reason': ('Original SET and consumer costs plus full-catalog maintenance independence are pending'
                           if retained_online else 'Complete physical producer/consumer request costs are unknown'),
                'baseline_cost': None}
        # SELECT producer estimates do not establish a physical handoff to the
        # consumer, for consumer-local and consumer-prefix rewrites either.
        baseline = None if sources or retained_online or missing else query_estimates[qid]['work']
        uses = [use for owner in owners for use in by_owner.get(owner, [])]
        physical_variants = {}

        def oracle(bundle):
            grouped = {}
            for use in bundle["uses"]:
                grouped.setdefault(owner_of(use), []).append(use)
            if any(source in grouped for source in sources):
                # A read-only producer SELECT does not hand its values to the
                # subsequent graph consumer. Eliminate complete native producer
                # outputs through their declared property reads instead; never
                # price SELECT + an unchanged consumer as a physical rewrite.
                try:
                    rendered = materialized_source_consumer(
                        enumeration, query, grouped, candidates, accesses, sources)
                except (ValueError, KeyError, IndexError, TypeError) as error:
                    return {"status": "unsupported", "reason": "Producer handoff: " + str(error)}
                if set(rendered['requires']) != set(bundle['explicit_views']):
                    return {"status": "unsupported", "reason": "Producer substitution omitted a requested view"}
                jid = "joint-component-" + digest([qid, rendered['cypher'], query.get('parameter_types', {})])
                indices = sorted(source_indices[id(use)] for use in bundle['uses'])
                diagnostic_jobs[jid] = {'id': jid, 'cypher': rendered['cypher'],
                                        'parameter_types': query.get('parameter_types', {})}
                unpriced_pipeline_proposals.append({
                        'id': bundle['id'], 'query_id': qid, 'status': 'unpriced_diagnostic',
                        'semantic_check': 'rule_checked_under_declared_contracts',
                        'cost_scope': 'unknown_until_complete_physical_request_measurement',
                        'requires': rendered['requires'], 'source_ids': sources,
                        'job_id': jid,
                        'evidence': {'components': [{'owner': qid, 'job_id': jid}],
                                     'rewrites': [{'owner': qid, 'rewrite': rendered['evidence']}],
                                     'use_indices': indices,
                                     'source_stages_supplied_by_retained_producers': sources,
                                     'cost_method': 'complete rewritten consumer; producer computations removed by final native materializations',
                                     'baseline_cost_contract': 'Read-only SELECT work estimates are not accepted as physical request costs; time original online updates and consumer in one sequential sample',
                                     'execution_equivalence': 'Require full native output presence/value and complete consumer result validation'},
                        'provenance': 'Automatic final source prefixes, declared catalog projections, and scoped original consumer reads; no manual solution input'})
                return {'status': 'unsupported', 'reason':
                        'Full physical producer/consumer request costs are unknown; native consumer text retained in unpriced_pipeline_proposals'}
            if sources and not retained_online:
                return {'status': 'unsupported', 'reason':
                        'Complete physical producer/consumer request costs are unknown; consumer-local and consumer-prefix plans remain unpriced'}
            prefix = any(use.get("scope") == "prefix" for use in grouped.get(qid, []))
            if prefix and any(source in grouped for source in sources):
                return {"status": "unsupported", "reason":
                        "Consumer prefix uses retained final producers; additional producer rewrites are redundant in this supported pipeline model"}
            owner_variants = []
            for owner in ([qid] if retained_online else owners):
                if prefix and owner in sources:
                    continue
                choices = grouped.get(owner, [])
                if not choices:
                    owner_variants.append([({'owner': owner,
                        'baseline_work': query_estimates.get(owner, {}).get('work')}, None)])
                    continue
                if any(cid not in accesses for use in choices for cid in use["candidate_ids"]):
                    return {"status": "unsupported", "reason": "No typed hypothetical access for a required view"}
                cache_key = (owner, tuple(sorted(source_indices[id(use)] for use in choices)))
                if collect is not None:
                    # Collection pass: record what the ordered pass may render.
                    if cache_key not in render_cache:
                        render_cache[cache_key] = None
                        collect.append((owner, tuple(source_indices[id(use)] for use in choices)))
                    continue
                if cache_key not in render_cache:
                    ordered = (owner, tuple(source_indices[id(use)] for use in choices))
                    if ordered in prerendered:
                        render_cache[cache_key] = prerendered[ordered]
                    else:
                        render_cache[cache_key] = renderer(queries[owner]["cypher"], choices, accesses,
                                                           candidates, **render_options(owner))
                rendered_alternatives = render_cache[cache_key]
                if isinstance(rendered_alternatives, dict):
                    # Preserve the single-result custom renderer contract.
                    rendered_alternatives = [rendered_alternatives]
                if not rendered_alternatives or len(rendered_alternatives) > 4:
                    return {'status': 'unsupported', 'reason': 'Expected one to four proved physical filter variants'}
                expected = {cid for use in choices for cid in use["candidate_ids"]}
                variants = []
                for rendered in rendered_alternatives:
                    if rendered.get('status') != 'rewritten':
                        return {'status': 'unsupported', 'reason': rendered.get('reason', 'Complete query rewrite unsupported')}
                    if set(rendered.get('requires', [])) != expected:
                        return {'status': 'unsupported', 'reason': 'Rewrite failed to account for every requested view use'}
                    jid = 'joint-component-' + digest([owner, rendered['cypher'], queries[owner].get('parameter_types', {})])
                    jobs[jid] = {'id': jid, 'cypher': rendered['cypher'],
                                 'parameter_types': queries[owner].get('parameter_types', {})}
                    job_records[jid] = {'owner': owner, 'use_indices': list(cache_key[1]),
                                       'requires': sorted(expected), 'evidence': rendered.get('evidence', {})}
                    variants.append(({'owner': owner, 'job_id': jid},
                                     {'owner': owner, 'rewrite': rendered.get('evidence', {})}))
                owner_variants.append(variants)
            if collect is not None:
                return {'status': 'unsupported', 'reason': 'render collection pass'}
            variants = [{'components': [component for component, _ in rows],
                         'rewrites': [rewrite for _, rewrite in rows if rewrite is not None]}
                        for rows in itertools.product(*owner_variants)]
            if retained_online:
                for variant in variants:
                    if len(variant['components']) != 1 or 'job_id' not in variant['components'][0]:
                        return {'status': 'unsupported', 'reason': 'Retained SET pipeline requires one complete rewritten consumer'}
                    variant['components'][0]['role'] = 'consumer'
                    variant['components'] = copy.deepcopy(baseline_components[qid][:-1]) + variant['components']
            if len(variants) > 4:
                return {'status': 'unsupported', 'reason': 'Complete-query physical filter variants exceed the bound of four'}
            physical_variants[bundle['id']] = variants
            return {"status": "pending", "semantic_check": "passed", "cost_scope": "whole_query_pipeline",
                    "requires": bundle["explicit_views"], "job_id": bundle["id"],
                    "evidence": {**variants[0],
                                 "use_indices": sorted(source_indices[id(use)] for use in bundle["uses"]),
                                 "source_stages_supplied_by_retained_producers": sources if prefix else [],
                                 **({'retained_online_request': RETAINED_ONLINE_VERSION,
                                     'original_set_producers_retained_once': True,
                                     'maintenance_check_pending': True} if retained_online else {}),
                                 "cost_method": "sum of complete executed pipeline components; no summation of singleton savings"},
                    "provenance": "Enumerator-verified Usage atoms composed with preserved query boundaries; every changed component is rebound and replanned"}

        result = enumerate_query_plans(qid, uses, candidates, oracle, baseline=None if baseline is None else str(baseline),
                                       component_query_ids=sources, max_views=max_views,
                                       max_plans=max_plans, max_combinations=max_combinations)
        if collect is not None:
            return out
        logical_plans = result['pending_plans']
        expanded = []
        # Keep the original cost-independent Usage exploration order. Visit
        # one variant from every accepted Usage before its next subset. The
        # public max_plans limit still bounds final pending plans, not merely
        # their logical parents; any omitted subsets are reported explicitly.
        for variant_number in range(max((len(physical_variants[p['id']]) for p in logical_plans), default=0)):
            for plan in logical_plans:
                variants = physical_variants[plan['id']]
                if variant_number >= len(variants):
                    continue
                row = copy.deepcopy(plan)
                row['baseline'] = baseline
                row['evidence'].update(copy.deepcopy(variants[variant_number]))
                if variant_number:
                    row['id'] = 'joint-' + digest([plan['id'], variants[variant_number]['components']])
                    row['job_id'] = row['id']
                if len(variants) > 1:
                    row['evidence']['physical_filter_variant'] = {
                        'usage_plan_id': plan['id'], 'ordinal': variant_number,
                        'variant_count': len(variants), 'uses_costs': False}
                expanded.append(row)
        admitted = expanded[:max_plans]
        out["pending"] = admitted
        details = result['plan_generation']['queries'][qid]
        omitted = len(expanded) - len(admitted)
        details['pending_count'] = len(admitted)
        details['counts'].update(pending_plans=len(admitted), logical_usage_plans=len(logical_plans),
            physical_filter_variant_plans=len(admitted) - len(logical_plans),
            unemitted_physical_filter_variants=omitted)
        details['scope']['physical_filter_variants'] = 'all proved zero-weight COUNT presence subsets; at most four per Usage'
        if omitted:
            details['truncated'] = True
            details['generation_complete'] = False
            details['truncation_reasons'].append('max_plans_physical_filter_variants')
        out["details"] = details
        return out

    jobs, job_records, pending, generations = {}, {}, [], {}
    diagnostic_jobs, unpriced_pipeline_proposals = {}, []
    missing_baselines, unpriced_pipeline_queries = {}, {}
    selected = [(qid, query) for qid, query in sorted(queries.items())
                if query.get("role") != "computation_source"]
    weights = [sum(len(by_owner.get(owner, [])) for owner in query_source_closure(queries, qid) + [qid])
               for qid, _ in selected]
    if parallel_workers(workers, len(selected)) > 1:
        # The proposal order never depends on oracle answers; only reaching
        # max_plans stops early. A pass whose oracle accepts nothing therefore
        # visits a superset of the bundles, so every render the ordered pass
        # needs is computed here, in parallel and across heavy queries.
        def collect(qid, query):
            found = []
            prepare_query(qid, query, collect=found)
            return found

        # Few large forks suffice for the per-query passes; rendering scales.
        query_workers = min(parallel_workers(workers, len(selected)), QUERY_WORKERS)
        needed = list(dict.fromkeys(item for found in map_queries(collect, selected, weights, query_workers)
                                    for item in found))

        def render_chunk(chunk):
            rendered = []
            for owner, indices in chunk:
                try:
                    rendered.append(renderer(queries[owner]["cypher"], [use_by_index[i] for i in indices],
                                             accesses, candidates, **render_options(owner)))
                except Exception:  # noqa: BLE001 - rendered again, in order, if actually reached
                    rendered.append(_NotRendered())
            return rendered

        chunks = [needed[i:i + 32] for i in range(0, len(needed), 32)]
        for chunk, rendered in zip(chunks, map_queries(render_chunk, [(c,) for c in chunks],
                                                       [0] * len(chunks), workers)):
            prerendered.update((key, value) for key, value in zip(chunk, rendered)
                               if not isinstance(value, _NotRendered))
    else:
        query_workers = workers
    for out in map_queries(prepare_query, selected, weights, query_workers):
        qid = out["qid"]
        if out["missing"] is not None:
            missing_baselines[qid] = out["missing"]
        if out["unpriced_query"] is not None:
            unpriced_pipeline_queries[qid] = out["unpriced_query"]
        jobs.update(out["jobs"])
        job_records.update(out["job_records"])
        diagnostic_jobs.update(out["diagnostic_jobs"])
        unpriced_pipeline_proposals.extend(out["unpriced_pipeline_proposals"])
        if out["details"] is not None:
            pending.extend(out["pending"])
            generations[qid] = out["details"]
    used_jobs = {component['job_id'] for plan in pending for component in plan['evidence']['components']
                 if 'job_id' in component}
    jobs = {jid: job for jid, job in jobs.items() if jid in used_jobs}
    job_records = {jid: record for jid, record in job_records.items() if jid in used_jobs}
    result = {"jobs": list(jobs.values()), "job_records": job_records, "pending_plans": pending,
            "planning_only": planning_only,
            "candidate_generation": summarize_coverage(enumeration)['candidate_generation'],
            "diagnostic_jobs": list(diagnostic_jobs.values()),
            "unpriced_pipeline_proposals": unpriced_pipeline_proposals,
            "unpriced_pipeline_queries": unpriced_pipeline_queries,
            "queries": generations, "missing_baselines": missing_baselines,
            "limits": {"max_views": max_views, "max_plans": max_plans, "max_combinations": max_combinations}}
    if online_commands is not None:
        result.update(baseline_components=baseline_components, online_producer_jobs=online_producer_jobs,
                      retained_online_requests=online_records, retained_online_version=RETAINED_ONLINE_VERSION)
    return result


def price_joint_jobs(prepared, raw_plans, baseline_plans, statistics, estimator):
    planned = {p["id"]: p for p in raw_plans.get("queries", [])}
    estimates, errors = {}, {}
    for job in prepared["jobs"]:
        jid, owner = job["id"], prepared["job_records"][job["id"]]["owner"]
        try:
            plan = planned.get(jid, {})
            if not plan.get("ok"):
                raise ValueError(plan.get("error", "Planning did not finish this complete component"))
            expected_columns = baseline_plans.get("baseline:" + owner, {}).get("columns")
            if expected_columns is not None and plan.get("columns") != expected_columns:
                raise ValueError("Rewritten query output names/types differ from the original query")
            context = statistics.for_query(owner) if hasattr(statistics, 'for_query') else statistics
            estimate = estimator(plan, job["cypher"], context)
            if isinstance(estimate.get('work'), bool) or Fraction(str(estimate.get('work'))) < 0:
                raise ValueError('Expected an explicit nonnegative complete-component cost')
            estimates[jid] = estimate
        except (ValueError, KeyError, TypeError, ZeroDivisionError) as error:
            errors[jid] = str(error)
    alternatives, failed = [], []
    for proposal in prepared["pending_plans"]:
        evidence = proposal.get('evidence', {})
        if (proposal['query_id'] in prepared.get('unpriced_pipeline_queries', {})
                or evidence.get('source_stages_supplied_by_retained_producers')
                or any(c.get('owner') != proposal['query_id'] for c in evidence.get('components', []))):
            failed.append({'query': proposal['query_id'], 'id': proposal['id'], 'jobs': [],
                           'reasons': ['Complete physical producer/consumer request costs are unknown; SELECT work cannot supply a pipeline baseline']})
            continue
        if proposal.get('cost_scope') not in ('whole_query', 'whole_query_pipeline'):
            failed.append({'query': proposal['query_id'], 'id': proposal['id'], 'jobs': [],
                           'reasons': ['A diagnostic or unknown pipeline cost scope cannot enter selection']})
            continue
        components = proposal["evidence"]["components"]
        if not components:
            failed.append({'query': proposal['query_id'], 'id': proposal['id'], 'jobs': [],
                           'reasons': ['Complete plan has no execution components']})
            continue
        missing = [c["job_id"] for c in components if "job_id" in c and c["job_id"] not in estimates]
        if missing:
            failed.append({"query": proposal["query_id"], "id": proposal["id"], "jobs": missing,
                           "reasons": [errors.get(jid, 'Unknown component job: ' + jid) for jid in missing]})
            continue
        try:
            values = [estimates[c['job_id']]['work'] if 'job_id' in c else c['baseline_work'] for c in components]
            if any(isinstance(value, bool) or Fraction(str(value)) < 0 for value in values):
                raise ValueError('Expected nonnegative component costs')
            value = sum(values)
        except (KeyError, ValueError, TypeError, ZeroDivisionError) as error:
            failed.append({'query': proposal['query_id'], 'id': proposal['id'], 'jobs': [],
                           'reasons': ['Unknown complete-plan cost: ' + str(error)]})
            continue
        row = copy.deepcopy(proposal)
        row["cost"] = value
        row["query"] = row["query_id"]
        row["method"] = "joint_complete_query_replanning"
        row["used_use_indices"] = row["evidence"]["use_indices"]
        row["evidence"]["full_query_replanned"] = True
        for rewritten in row["evidence"].get("rewrites", []):
            rewritten["rewrite"]["full_query_replanned"] = True
        alternatives.append(row)
    query_details = copy.deepcopy(prepared["queries"])
    for qid, details in query_details.items():
        failures = [x for x in failed if x["query"] == qid]
        accepted = [x for x in alternatives if x["query"] == qid]
        details["pending_count"] = 0
        details["planning_failures"] = failures
        details["complete"] = details.get("generation_complete") is True and not details.get("unsupported") and not failures
        details["counts"]["pending_plans"] = 0
        details["counts"]["priced_plans"] = len(accepted)
        details["counts"]["multi_view_plans"] = sum(len(p["explicit_views"]) > 1 for p in accepted)
    coverage = {"complete": bool(query_details) and all(q["complete"] for q in query_details.values())
                            and not prepared["missing_baselines"],
                "truncated": any(q["truncated"] for q in query_details.values()),
                "supported_scopes": ["enumerator-proved multi-view Usage within one QueryPart",
                                     "boundary-preserving cross-QueryPart and prefix-plus-residual rewrites"],
                "unsupported_scopes": ["unlisted or unsupported query rewrites", "combinations beyond reported search limits",
                                       "physical producer/consumer requests without complete request costs"],
                "limits": prepared["limits"], "queries": query_details,
                "missing_baselines": prepared["missing_baselines"], "pending_count": 0}
    layers = summarize_coverage(prepared=prepared, cost_coverage={
        'complete': not errors and not failed and not prepared.get('missing_baselines')
                    and not prepared.get('unpriced_pipeline_queries')
                    and raw_plans.get('complete') is True,
        'scope': 'all_supplied_baselines_and_complete_plans',
        'planner_complete': raw_plans.get('complete'),
        'component_errors': copy.deepcopy(errors), 'failed_plans': copy.deepcopy(failed),
        'missing_baselines': copy.deepcopy(prepared.get('missing_baselines', {})),
        'unpriced_pipeline_queries': copy.deepcopy(prepared.get('unpriced_pipeline_queries', {})),
        'expected_plan_count': len(prepared['pending_plans']), 'priced_plan_count': len(alternatives)})
    coverage.update(complete=layers['coverage_summary']['complete'],
                    truncated=layers['coverage_summary']['truncated'],
                    generation_complete=layers['plan_generation']['complete'],
                    candidate_generation=layers['candidate_generation'], cost_coverage=layers['cost_coverage'])
    return {"alternatives": alternatives, "component_estimates": estimates, "component_errors": errors,
            "coverage": layers,
            "failed_plans": failed, "plan_generation": coverage,
            "unpriced_pipeline_proposals": copy.deepcopy(prepared.get('unpriced_pipeline_proposals', [])),
            "unpriced_pipeline_queries": copy.deepcopy(prepared.get('unpriced_pipeline_queries', {})),
            "multi_view_plans": sum(len(p["explicit_views"]) > 1 for p in alternatives),
            "max_views_in_plan": max((len(p["explicit_views"]) for p in alternatives), default=0)}
