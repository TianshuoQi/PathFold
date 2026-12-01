#!/usr/bin/env python3
"""Add explicit estimated online-update requests to a full native cost profile.

This is metadata planning and an explicitly parameterized logical work model.
It does not execute SET/FILL, infer seconds, or treat a source SELECT as a full
online update. Partial producer rewrites retain writes and carrier recovery;
proved full producer materializations remove those online stages.
"""
import argparse
import copy
from fractions import Fraction
import hashlib
import json
from pathlib import Path

if not __package__:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from selection.coverage import require_model_identity, require_logical_batch_model, summarize_coverage
from myscripts.index_statistics_cost_model import COST_MODEL_VERSION

if __package__:
    from .automatic_index_pipeline import materialized_source_consumer
    from .estimate_bi_index_costs import Statistics, catalog_properties, dump, estimate_plan, run_probe, UNIT
    from .estimate_joint_index_plans import prepare_joint_jobs, price_joint_jobs, query_source_closure
    from .estimate_native_index_costs import plan_batches, sha, known_problem
    from .evaluate_index_candidates import evaluate_cost_profile, inventory
    from .index_native_cost_catalog import hypothetical_native_catalog
    from .index_online_request_costs import compile_terminal_edge_update, estimate_online_producer, estimate_complete_request
    from .measure_index_runtime import EngineGuard
else:
    from automatic_index_pipeline import materialized_source_consumer
    from estimate_bi_index_costs import Statistics, catalog_properties, dump, estimate_plan, run_probe, UNIT
    from estimate_joint_index_plans import prepare_joint_jobs, price_joint_jobs, query_source_closure
    from estimate_native_index_costs import plan_batches, sha, known_problem
    from evaluate_index_candidates import evaluate_cost_profile, inventory
    from index_native_cost_catalog import hypothetical_native_catalog
    from index_online_request_costs import compile_terminal_edge_update, estimate_online_producer, estimate_complete_request
    from measure_index_runtime import EngineGuard


def text_sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def complete_request_coverage(profile, upstream, errors, source_pricing=None):
    """Reconcile previously unknown pipeline costs with the complete requests.

    Pricing a pipeline baseline resolves that gap only. Failed ordinary plans
    and failed source rewrites remain blockers, even with a baseline fallback.
    """
    missing = []
    for qid, row in profile['query_costs'].items():
        for identifier, quantity in [('baseline:' + qid, row.get('baseline', {}))] + [
                (p['id'], p.get('cost', {})) for p in row.get('alternatives', [])]:
            try:
                value = quantity.get('value')
                if isinstance(value, bool) or Fraction(str(value)) < 0:
                    raise ValueError
            except (ValueError, TypeError, ZeroDivisionError):
                missing.append(identifier)
    blockers = {'estimation_errors': copy.deepcopy(errors),
        'ordinary_component_errors': copy.deepcopy(upstream.get('component_errors', {})),
        'ordinary_failed_plans': copy.deepcopy(upstream.get('failed_plans', [])),
        'missing_costs': sorted(missing)}
    if upstream.get('planner_complete') is False:
        blockers['ordinary_planner_incomplete'] = True
    if source_pricing is not None and source_pricing.get('complete') is not True:
        blockers['source_pricing'] = copy.deepcopy(source_pricing)
    if (upstream.get('complete') is False and not any(upstream.get(key) for key in
            ('component_errors', 'failed_plans', 'missing_baselines', 'unpriced_pipeline_queries'))
            and upstream.get('planner_complete') is not False):
        blockers['unexplained_upstream_incompleteness'] = True
    return {'complete': not any(blockers.values()),
        'scope': 'all_supplied_baselines_and_complete_plans', **blockers,
        'priced_plan_count': sum(len(row.get('alternatives', [])) for row in profile['query_costs'].values()),
        'baseline_count': len(profile['query_costs']), 'upstream': copy.deepcopy(upstream)}


def validate_materialized_proposal(native, query, proposal, job, candidates, accesses, compiled, expected):
    """Rebuild the static source-elimination proof from the current Usage atoms.

    A saved assertion that a carrier domain is complete is not sufficient.
    Re-rendering binds the proof to today's source, candidate definitions,
    declared typed domain, and exact complete consumer. Runtime equality and
    property presence/value checks remain explicitly unperformed.
    """
    if sorted(proposal['source_ids']) != sorted(expected):
        raise ValueError('Full materialization must account for every original online source')
    indices = proposal['evidence']['use_indices']
    if (not isinstance(indices, list) or not indices or any(type(i) is not int or i < 0 or i >= len(native['uses']) for i in indices)
            or len(set(indices)) != len(indices)):
        raise ValueError('Materialization proof needs exact unique current Usage indices')
    grouped = {}
    for index in indices:
        use = native['uses'][index]
        grouped.setdefault(use['source'].rsplit('/', 2)[0], []).append(use)
    rendered = materialized_source_consumer(native, query, grouped, candidates, accesses, expected)
    if job.get('execution_boundary_rule'):
        from myscripts.index_execution_costs import BOUNDARY_RULE
        from myscripts.index_execution_boundaries import preserve_match_boundaries
        if job['execution_boundary_rule'] != BOUNDARY_RULE:
            raise ValueError('Unknown execution boundary rule')
        rendered['cypher'] = preserve_match_boundaries(rendered['cypher'])
    if rendered['cypher'] != job['cypher'] or set(rendered['requires']) != set(proposal['requires']):
        raise ValueError('Saved materialized consumer or candidate requirements differ from the current proved rewrite')
    substitutions = rendered['evidence']['producer_substitutions']
    if sorted(row['source_id'] for row in substitutions) != sorted(expected):
        raise ValueError('The current materialization proof omits or duplicates an online source')
    for substitution in substitutions:
        sid = substitution['source_id']
        if (substitution.get('source_sha256') != compiled[sid]['normalized_source_sha256']
                or substitution.get('producer_execution') != 'eliminated_by_complete_materialization'
                or substitution.get('candidate_id') not in proposal['requires']
                or substitution.get('domain', {}).get('total_carrier_domain') is not True
                or substitution.get('domain', {}).get('unique_endpoints') is not True):
            raise ValueError('Full producer elimination is not bound to its compiled original update')
    return rendered


def extend_profile(original, base, schema_path, statistics_path, source_root, model, probe, output,
                   *, max_plans=2048, max_combinations=65536, reuse=False):
    import yaml
    base, directory = Path(base), Path(output)
    directory.mkdir(parents=True, exist_ok=True)
    dump(directory / 'status.json', {'status': 'running', 'actual_speedup_measured': False})
    if json.loads((base / 'status.json').read_text()).get('status') not in ('ready', 'needs_cost_data'):
        raise ValueError('Native base estimation is not finalized')
    software = {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                for name in ('estimate_online_index_plans.py', 'index_online_request_costs.py',
                             'automatic_index_pipeline.py',
                             'estimate_native_index_costs.py', 'index_native_cost_catalog.py',
                             'index_native_materialization.py', 'rewrite_index_query.py',
                             'index_native_functional_projection.py',
                             'index_rewrite_group_uniqueness.py', 'index_query_plan_combinations.py',
                             'index_candidate_domain_reads.py', 'index_native_presence.py', 'index_statistics_cost_model.py', 'index_stage_statistics.py',
                             'index_native_storage_model.py', 'index_execution_costs.py', 'index_execution_boundaries.py',
                             'estimate_bi_index_costs.py', 'estimate_joint_index_plans.py')}
    dump(directory / 'software-inputs.json', software)
    profile = json.loads((base / 'cost-profile.json').read_text())
    if model.get('cost_unit') != UNIT or profile.get('cost_unit') != UNIT:
        raise ValueError('The online request model and native estimates must share one named cost unit')
    native = json.loads((base / 'native-enumeration.json').read_text())
    costs = json.loads((base / 'cost-evidence.json').read_text())
    statistics = json.loads(Path(statistics_path).read_text())
    require_logical_batch_model(statistics)
    if statistics.get('selection_statistics', {}).get('version') == 1:
        require_model_identity(profile, statistics, COST_MODEL_VERSION)
    upstream_cost_coverage = copy.deepcopy(profile.get('cost_coverage', {}))
    schema = yaml.safe_load(Path(schema_path).read_text())
    native_catalog = hypothetical_native_catalog(original, schema, statistics, costs['candidate_storage'])
    if native_catalog['enumeration'] != native:
        raise ValueError('Native candidates, Usage proofs or workload inputs changed; rerun base estimation first')
    if (native_catalog['statistics'] != json.loads((base / 'native-statistics.json').read_text())
            or native_catalog['schema'] != yaml.safe_load((base / 'native-schema.yaml').read_text())):
        raise ValueError('Schema/statistics differ from the frozen native base estimates')
    guard = EngineGuard(Path(probe))
    if json.loads((base / 'planner-engine.json').read_text())['digest'] != guard.digest:
        raise ValueError('Native estimates and online estimates use different planner/library fingerprints')
    native_stats = Statistics(native_catalog['statistics'])
    source_plans = {p['id']: p for p in json.loads((base / 'source-output.json').read_text())['queries']}
    queries = {q['id']: q for q in native['input']['queries']}
    candidates = {c['id']: c for c in native['candidates']}
    sources = {qid: q for qid, q in queries.items() if q.get('role') == 'computation_source'}
    properties = catalog_properties(native)
    common_job = {'schema': str((base / 'native-schema.yaml').resolve()),
        'stats_path': str((base / 'native-statistics.json').resolve()), 'catalog_properties': properties,
        'planner_engine_digest': guard.digest}
    declarations = original['input'].get('constraints', {}).get('relationships', [])
    relation_schema = {e['type_name']: e for e in schema['schema']['edge_types']}
    stats = Statistics(statistics)
    statistics_sha = hashlib.sha256(Path(statistics_path).read_bytes()).hexdigest()
    compiled, lookups, errors, original_inputs = {}, {}, {}, {}
    for sid, source in sources.items():
        try:
            projections = source['computation_source_spec']['catalog_projections']
            if len(projections) != 1 or projections[0]['kind'] != 'edge':
                raise ValueError('A single scalar edge producer projection is required')
            relation = projections[0]['relationship_type']
            if not any(relation in row.get('types', []) and row.get('unique_endpoints') is True for row in declarations):
                raise ValueError('Typed carrier endpoint uniqueness is not a declared input constraint')
            pairs = relation_schema[relation]['vertex_type_pair_relations']
            if len(pairs) != 1:
                raise ValueError('A single typed carrier domain is required')
            source_label, destination_label = pairs[0]['source_vertex'], pairs[0]['destination_vertex']
            if (relation, source_label, destination_label) not in stats.edges:
                raise ValueError('Typed carrier edge statistics are missing; unknown count is not zero')
            count = stats.edge_domain(relation, [source_label], [destination_label])
            source_vertices, destination_vertices = stats.domain([source_label]), stats.domain([destination_label])
            if count and (not source_vertices or not destination_vertices):
                raise ValueError('A positive carrier count cannot have an empty typed endpoint domain')
            root = Path(source_root).resolve()
            filename = (root / source['computation_source_spec']['provenance']['file']).resolve()
            if root not in filename.parents:
                raise ValueError('Original producer provenance escapes the source root')
            text = filename.read_text()
            original_inputs[str(filename.resolve())] = text_sha(text)
            contract = {'relationship_type': relation, 'source_label': source_label,
                'destination_label': destination_label, 'carrier_count': count,
                'unique_endpoints': True, 'statistics_sha256': statistics_sha}
            compiled[sid] = compile_terminal_edge_update(source, text, contract)
            if model.get('degree_assumption') != 'uniform_typed_in_and_out_degree':
                raise ValueError('Explicit supported degree-distribution assumption is required')
            lookup = copy.deepcopy(model['lookup_counts'])
            lookup.update(reverse_probes_per_assignment=str(max(Fraction(1), Fraction(count, destination_vertices)) if count else 0),
                          endpoint_probes_per_assignment=str(max(Fraction(1), Fraction(count, source_vertices)) if count else 0),
                          basis='Uncalibrated uniform typed in/out-degree assumption, with one successful probe per nonempty carrier minimum. Reverse probes total max(E,E^2/V); actual sum(indegree^2) is not measured.')
            lookups[sid] = lookup
        except (KeyError, ValueError, TypeError, OSError) as error:
            compiled.pop(sid, None)
            errors[sid] = str(error)
    dump(directory / 'compiled-producers.json', compiled)
    dump(directory / 'request-model.json', model)
    computation_jobs = [{'id': sid, 'cypher': record['read_cypher']} for sid, record in compiled.items()]
    from myscripts.index_execution_costs import execution_job, prepare_native_boundaries
    computation_jobs = [execution_job(job, job['id'], statistics) for job in computation_jobs]
    raw = run_probe(probe, {**common_job, 'queries': computation_jobs}, directory,
                    'original-producer-computation', 300, reuse) if computation_jobs else {'queries': []}
    originals = {row['id']: row for row in raw['queries']}
    producers = {}
    for sid, record in compiled.items():
        try:
            planned = originals.get(sid, {})
            columns = planned.get('columns', [])
            if (len(columns) != 2 or columns[0].get('name') != '__online_carrier'
                    or columns[1].get('name') != '__online_value'
                    or columns[1].get('type') != record['value_type']):
                raise ValueError('Original producer read plan does not expose its carrier and declared scalar type')
            reading = estimate_plan(planned, record['read_cypher'], native_stats)
            producers[sid] = estimate_online_producer(record, {**reading, 'cost_unit': UNIT,
                'cypher_sha256': record['read_sha256']}, model, lookup_assumption=lookups[sid])
        except (KeyError, ValueError, TypeError) as error:
            errors[sid] = str(error)
    source_enum = dict(native)
    source_enum['input'] = dict(native['input'])
    source_enum['input']['queries'] = [dict(q, role='workload') for sid, q in sources.items() if sid in producers]
    source_enum['uses'] = [u for u in native['uses'] if u['source'].rsplit('/', 2)[0] in producers]
    source_enum['coverage'] = [c for c in native.get('coverage', []) if c['source'].rsplit('/', 2)[0] in producers]
    prepared = prepare_joint_jobs(source_enum, candidates, native_catalog['accesses'], costs['query_estimates'],
        max_views=max(1, len(candidates)), max_plans=max_plans, max_combinations=max_combinations,
        baseline_plans=source_plans)
    prepare_native_boundaries(prepared, statistics)
    dump(directory / 'source-rewrite-prepared.json', prepared)
    rewritten_raw = plan_batches(probe, prepared, common_job, directory,
                                 timeout=300, reuse=reuse, execution_statistics=statistics) if prepared['jobs'] else {'queries': [], 'complete': True}
    rewritten = price_joint_jobs(prepared, rewritten_raw, source_plans, native_stats, estimate_plan)
    jobs_by_id = {job['id']: job for job in prepared['jobs']}
    original_prepared = json.loads((base / 'prepared.json').read_text())
    diagnostics = original_prepared.get('diagnostic_jobs', [])
    diagnostic_owners = {p['job_id']: p['query_id'] for p in original_prepared.get('unpriced_pipeline_proposals', [])}
    planned_diagnostics = [execution_job(job, diagnostic_owners.get(job['id']), statistics) for job in diagnostics]
    raw_diagnostics = run_probe(probe, {**common_job, 'queries': planned_diagnostics}, directory,
                                'materialized-consumers', 300, reuse) if diagnostics else {'queries': []}
    diagnostic_jobs = {job['id']: job for job in diagnostics}
    diagnostic_plans = {p['id']: p for p in raw_diagnostics['queries']}
    context_id = 'native-full-request-point-model:' + sha({'base_context': profile['context'],
        'model': model, 'compiled': compiled, 'original_inputs': original_inputs,
        'planner_digest': guard.digest, 'software': software,
        'original_read_plans': raw, 'source_rewrite_plans': rewritten_raw,
        'materialized_consumer_plans': raw_diagnostics})[:20]

    def quantity(value, provenance):
        return {'value': str(value), 'unit': UNIT, 'evidence': 'estimated',
                'context_id': context_id, 'provenance': provenance}

    # Bring original coefficients into the new common context, recording the
    # entire original context. Scalar query dispatch is charged consistently.
    profile['context'] = {**profile['context'], 'id': context_id,
        'cost_model': 'native-row-work-with-explicit-online-operations-v1',
        'base_context': profile['context'], 'request_model': model}
    for entry in profile['candidate_costs'].values():
        entry['storage']['context_id'] = context_id
    dispatch = Fraction(str(model['coefficients']['consumer_dispatch']))
    for entry in profile['query_costs'].values():
        for q in [entry['baseline']] + [p['cost'] for p in entry['alternatives']]:
            q['context_id'] = context_id
            if q.get('value') is not None:
                q['value'] = str(Fraction(str(q['value'])) + dispatch)
    request_baselines, source_alternatives, materialized_alternatives = {}, [], []

    def consumer(qid, cypher, reading):
        return {'work': reading['work'], 'cost_unit': UNIT, 'cypher_sha256': text_sha(cypher),
                'scope': 'complete_consumer'}

    for qid, query in queries.items():
        if query.get('role') == 'computation_source':
            continue
        try:
            required = query_source_closure(queries, qid)
            if not required:
                continue
            if any(sid not in producers for sid in required):
                raise ValueError('A declared online source has no complete request cost contract')
            c = consumer(qid, query['cypher'], costs['query_estimates'][qid])
            baseline = estimate_complete_request(c, [producers[sid] for sid in required], model,
                                                 expected_source_ids=required)
            request_baselines[qid] = baseline
            profile['query_costs'][qid]['baseline'] = quantity(baseline['work'],
                'Original hash-bound online SET computations + property/carrier lookup + writes + transaction/handoff + complete consumer; all coefficients are explicit point estimates')
        except (KeyError, ValueError, TypeError) as error:
            errors[qid] = str(error)
            # Never inherit a stale producer-free baseline for a failed online
            # request. A valid baseline requires every original source.
            profile['query_costs'][qid] = {'baseline': {
                'value': None, 'unit': UNIT, 'evidence': None, 'context_id': context_id,
                'provenance': 'Complete online request baseline remains unknown: ' + str(error)},
                'alternatives': []}
            continue
        for plan in rewritten['alternatives']:
            sid = plan['query_id']
            if sid not in required:
                continue
            error_key = qid + '/source-plan/' + plan['id']
            try:
                sid = plan['query_id']
                components = plan['evidence']['components']
                if len(components) != 1 or 'job_id' not in components[0] or components[0].get('owner') != sid:
                    raise ValueError('A producer rewrite must contain exactly its own complete source computation')
                jid = components[0]['job_id']
                job = jobs_by_id[jid]
                job_record = prepared['job_records'][jid]
                if (job_record['owner'] != sid or set(job_record['requires']) != set(plan['explicit_views'])
                        or not set(plan['explicit_views']) <= set(plan['requires'])
                        or not set(plan['requires']) <= set(candidates)
                        or plan.get('cost_scope') not in {'whole_query', 'whole_query_pipeline'}
                        or plan.get('semantic_check') != 'passed'
                        or plan['evidence'].get('full_query_replanned') is not True):
                    raise ValueError('Source rewrite evidence is not a complete proved current native plan')
                reading = rewritten['component_estimates'][jid]
                proof = {'scope': 'complete_normalized_source_rewrite',
                    'source_basis_sha256': compiled[sid]['normalized_source_sha256'],
                    'rewritten_cypher_sha256': text_sha(job['cypher']),
                    'semantic_proof': 'rule_checked_under_declared_contracts', 'requires': plan['requires']}
                changed = estimate_online_producer(compiled[sid], {**reading, 'cost_unit': UNIT,
                    'cypher_sha256': text_sha(job['cypher'])}, model,
                    lookup_assumption=lookups[sid], computation_contract=proof)
                request = estimate_complete_request(c, [changed if s == sid else producers[s] for s in required],
                                                    model, expected_source_ids=required)
                row = {key: copy.deepcopy(plan[key]) for key in ('requires', 'explicit_views', 'read_use_count')}
                row.update(id='online-source-' + sha([qid, plan['id']])[:20],
                    cost=quantity(request['work'], 'Full source rewrite retains original online updates, explicit endpoint recovery, all other producers, and complete consumer'),
                    cost_scope='whole_query_pipeline', semantic_check='rule_checked_under_declared_contracts',
                    execution_validated=False, source_plan=plan['id'])
                profile['query_costs'][qid]['alternatives'].append(row)
                source_alternatives.append({'query': qid, 'plan': row['id'], 'estimate': request, 'changed_producer': changed})
            except (KeyError, ValueError, TypeError) as error:
                errors[error_key] = str(error)
    for proposal in original_prepared.get('unpriced_pipeline_proposals', []):
        qid = proposal['query_id']
        if qid not in request_baselines:
            continue
        try:
            expected = query_source_closure(queries, qid)
            job = diagnostic_jobs[proposal['job_id']]
            rendered = validate_materialized_proposal(native, queries[qid], proposal, job, candidates,
                                                     native_catalog['accesses'], compiled, expected)
            substitutions = rendered['evidence']['producer_substitutions']
            raw_plan = diagnostic_plans[proposal['job_id']]
            if raw_plan.get('columns') != source_plans['baseline:' + qid].get('columns'):
                raise ValueError('Materialized consumer output differs from the original')
            reading = estimate_plan(raw_plan, job['cypher'], native_stats.for_query(qid))
            request = estimate_complete_request(consumer(qid, job['cypher'], reading), [], model, expected_source_ids=[])
            row = {'id': proposal['id'], 'requires': proposal['requires'], 'explicit_views': proposal['requires'],
                'read_use_count': len(substitutions), 'cost_scope': 'whole_query_pipeline',
                'semantic_check': 'rule_checked_under_declared_contracts', 'execution_validated': False,
                'cost': quantity(request['work'], 'Complete replanned consumer; original online sources eliminated only by complete native materialization proofs')}
            profile['query_costs'][qid]['alternatives'].append(row)
            materialized_alternatives.append({'query': qid, 'plan': row['id'], 'estimate': request,
                                              'proof': rendered['evidence'], 'saved_proposal': proposal['evidence']})
        except (KeyError, ValueError, TypeError, IndexError) as error:
            errors[proposal['id']] = str(error)
    profile['plan_generation'] = {'complete': False, 'truncated': profile['plan_generation'].get('truncated', False)
        or rewritten['plan_generation'].get('truncated', False), 'ordinary': profile['plan_generation'],
        'online_source_rewrites': rewritten['plan_generation'],
        'supported_scopes': ['ordinary complete native query plans', 'one complete producer rewrite with retained online writes',
                             'proved full producer elimination with complete native consumer'],
        'unsupported_scopes': ['unlisted joint consumer and partial-producer combinations', 'unsupported or truncated rewrites']}
    profile['online_request_estimation'] = {'model': model, 'errors': errors,
        'priced_business_baselines': sorted(request_baselines), 'runtime_validated': False,
        'source_rewrite_alternatives': len(source_alternatives), 'materialized_alternatives': len(materialized_alternatives)}
    profile['cost_coverage'] = complete_request_coverage(profile, upstream_cost_coverage, errors,
        rewritten.get('coverage', {}).get('cost_coverage'))
    profile['coverage_summary'] = {'complete': False,
        'truncated': profile['plan_generation']['truncated'], 'completeness':
            'truncated' if profile['plan_generation']['truncated'] else 'partial',
        'scope': 'supplied_costed_complete_query_plans', 'global_rewrite_coverage_proven': False}
    profile.setdefault('candidate_generation', summarize_coverage(native)['candidate_generation'])
    profile['plan_fingerprint'] = sha({'base': profile.get('plan_fingerprint'), 'source_plans': rewritten_raw,
        'original_producers': raw, 'materialized_consumers': raw_diagnostics, 'request_model': model})
    profile['model_provenance'] = {**profile.get('model_provenance', {}),
        'online_estimator_sources': software, 'online_request_model_fingerprint': sha(model)}
    dump(directory / 'cost-profile.json', profile)
    dump(directory / 'native-enumeration.json', native)
    dump(directory / 'request-cost-evidence.json', {'compiled': compiled, 'original_inputs': original_inputs,
        'baselines': request_baselines, 'source_alternatives': source_alternatives,
        'materialized_alternatives': materialized_alternatives, 'errors': errors,
        'runtime_guarantee': None, 'actual_latency_measured': False})
    evaluation = evaluate_cost_profile(native, profile)
    dump(directory / 'evaluation.json', evaluation)
    problem, missing = known_problem(native, profile, evaluation)
    if problem is not None:
        dump(directory / 'provisional-known-cost-problem.json', problem)
    for name, digest in software.items():
        if hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest() != digest:
            raise ValueError('Software changed during online estimation: ' + name)
    guard.verify(full=True)
    dump(directory / 'status.json', {'status': evaluation['status'], 'unpriced_baseline_queries': missing,
        'priced_candidates': len({cid for q in profile['query_costs'].values() for p in q['alternatives'] for cid in p['requires']}),
        'candidate_count': len(candidates), 'complete_plan_count': sum(len(q['alternatives']) for q in profile['query_costs'].values()),
        'actual_speedup_measured': False, 'errors': errors})
    return profile, evaluation


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('enumeration', 'base-estimates', 'schema', 'statistics', 'source-root', 'request-model', 'output'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--probe', default='build/examples/cpp/estimate_index_queries')
    parser.add_argument('--reuse', action='store_true')
    parser.add_argument('--max-plans', type=int, default=2048)
    parser.add_argument('--max-combinations', type=int, default=65536)
    args = parser.parse_args(argv)
    profile, evaluation = extend_profile(json.loads(Path(args.enumeration).read_text()), args.base_estimates,
        args.schema, args.statistics, args.source_root, json.loads(Path(args.request_model).read_text()),
        args.probe, args.output, reuse=args.reuse,
        max_plans=args.max_plans, max_combinations=args.max_combinations)
    print(json.dumps({'status': evaluation['status'], 'candidate_count': len(profile['candidate_costs']),
                      'online_requests': profile['online_request_estimation']}))
    return 0 if evaluation['status'] == 'ready' else 2


if __name__ == '__main__':
    raise SystemExit(main())
