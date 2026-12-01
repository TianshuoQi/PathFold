"""Turn frozen producer policies into explicit complete executable requests.

There is no selection, cost fitting, manual catalog, or database access here.
Original producers execute once inside each baseline request. A full native
materialization removes a producer only after rechecking its current static
proof. Partial source rewrites remain unsupported until exact executable
carrier writeback is implemented; estimated SELECT work is never executed as
a substitute for the original online update.
"""
from __future__ import annotations

import copy
from fractions import Fraction
import hashlib
import json

if __package__:
    from .automatic_index_pipeline import original_producer_commands
    from .estimate_bi_index_costs import yaml_type
    from .estimate_joint_index_plans import query_source_closure
    from .estimate_online_index_plans import validate_materialized_proposal
    from .index_online_request_costs import compile_terminal_edge_update
    from .index_runtime_workload import bind_query_parameters
    from .measure_index_runtime import ordered_result
    from .rewrite_index_query import Unsupported, ident
else:
    from automatic_index_pipeline import original_producer_commands
    from estimate_bi_index_costs import yaml_type
    from estimate_joint_index_plans import query_source_closure
    from estimate_online_index_plans import validate_materialized_proposal
    from index_online_request_costs import compile_terminal_edge_update
    from index_runtime_workload import bind_query_parameters
    from measure_index_runtime import ordered_result
    from rewrite_index_query import Unsupported, ident


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _digest(value):
    return _sha(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False))


def _number(value, name):
    if value is None or isinstance(value, bool):
        raise ValueError(name + ' must be explicit and finite')
    try:
        result = Fraction(str(value))
    except (ValueError, TypeError, ZeroDivisionError) as error:
        raise ValueError(name + ' must be explicit and finite') from error
    if result < 0:
        raise ValueError(name + ' must be nonnegative')
    return result


def _one(rows, predicate, purpose):
    result = [row for row in rows if predicate(row)]
    if len(result) != 1:
        raise Unsupported('Expected exactly one ' + purpose)
    return result[0]


def producer_schema_commands(enumeration, source_ids, source_schema):
    """Declare only missing online-output fields, with no source precomputation.

    The schema must describe the actual clone before these explicit commands.
    Existing fields are accepted only with the declared type and typed carrier.
    Commands deliberately lack IF NOT EXISTS so unexpected schema drift fails.
    """
    queries = {query['id']: query for query in enumeration['input']['queries']}
    edges = source_schema['schema']['edge_types']
    commands, declared = [], {}
    for sid in source_ids:
        source = queries[sid]
        projections = source.get('computation_source_spec', {}).get('catalog_projections', [])
        if len(projections) != 1 or projections[0].get('kind') != 'edge':
            raise Unsupported('Online producer needs exactly one declared scalar edge output')
        projection = projections[0]
        relation, name, typ = (projection[key] for key in ('relationship_type', 'property', 'type'))
        edge = _one(edges, lambda row: row['type_name'] == relation, 'typed relationship schema')
        if len(edge.get('vertex_type_pair_relations', [])) != 1:
            raise Unsupported('Online output schema requires one declared typed carrier domain')
        expected = yaml_type(typ)
        key = relation, name
        if key in declared:
            if declared[key] != expected:
                raise Unsupported('Online producers disagree about a shared output property type')
            continue
        declared[key] = expected
        existing = [prop for prop in edge.get('properties', []) if prop['property_name'] == name]
        if len(existing) > 1 or existing and existing[0]['property_type'] != expected:
            raise Unsupported('Existing online producer output has a conflicting property type')
        if not existing:
            commands.append('ALTER TABLE ' + ident(relation) + ' ADD ' + ident(name) + ' ' + typ + ';')
    return commands


def prepare_frozen_pipeline_plan(enumeration, *, query_id, decision, selected_candidates,
                                 profile, native_prepared, online_evidence, accesses,
                                 source_schema, source_root):
    """Prepare an unbound baseline/selected pair for one frozen shared query.

    ``decision`` is the matching incumbent.query_plans row. Candidate membership
    and supplied decision costs are checked against the frozen estimated profile;
    neither this function nor parameter binding may reselect the plan. Baseline
    and full materialization are executable. Partial source rewrites raise
    Unsupported explicitly, leaving the policy unmeasured rather than changed.
    """
    queries = {query['id']: query for query in enumeration['input']['queries']}
    query = queries[query_id]
    if decision.get('query') != query_id or 'plan' not in decision:
        raise Unsupported('An explicit frozen decision for this shared query is required')
    if query.get('role') == 'computation_source':
        raise Unsupported('An online request must identify a business consumer')
    source_ids = query_source_closure(queries, query_id)
    if not source_ids:
        raise Unsupported('This helper prepares producer/consumer requests only')
    if (not isinstance(selected_candidates, (list, tuple)) or len(set(selected_candidates)) != len(selected_candidates)
            or any(not isinstance(cid, str) or not cid for cid in selected_candidates)):
        raise Unsupported('The frozen selected candidate IDs must be an explicit unique list')
    candidates = {candidate['id']: candidate for candidate in enumeration['candidates']}
    if not set(selected_candidates) <= set(candidates):
        raise Unsupported('Frozen selected IDs are outside the native candidate universe')
    costs = profile['query_costs'][query_id]
    baseline_cost = _number(costs['baseline'].get('value'), 'Complete request baseline cost')
    if 'baseline_cost' in decision and _number(decision['baseline_cost'], 'Frozen baseline cost') != baseline_cost:
        raise Unsupported('Frozen baseline cost differs from the supplied profile')
    plan_id = decision['plan']
    alternative = None if plan_id is None else _one(costs['alternatives'], lambda row: row['id'] == plan_id,
                                                  'frozen complete request alternative')
    selected_cost = baseline_cost if alternative is None else _number(alternative['cost'].get('value'), 'Complete selected request cost')
    if 'cost' in decision and _number(decision['cost'], 'Frozen selected cost') != selected_cost:
        raise Unsupported('Frozen selected cost differs from the supplied profile')
    if alternative is not None and (alternative.get('source_plan') is not None or any(
            row.get('query') == query_id and row.get('plan') == plan_id
            for row in online_evidence.get('source_alternatives', []))):
        raise Unsupported('Frozen partial producer rewrite has estimated work but no proved executable carrier writeback; do not substitute a consumer-only or baseline policy')
    commands = original_producer_commands(enumeration, source_ids, source_root)
    compiled = {}
    for sid, command in zip(source_ids, commands):
        old = online_evidence['compiled'][sid]
        current = compile_terminal_edge_update(queries[sid], command, old['carrier_contract'])
        if current != old:
            raise Unsupported('Original producer contract changed since the frozen profile: ' + sid)
        contract = current['carrier_contract']
        edge = _one(source_schema['schema']['edge_types'],
                    lambda row: row['type_name'] == contract['relationship_type'], 'original carrier schema')
        pairs = edge['vertex_type_pair_relations']
        if len(pairs) != 1 or (pairs[0]['source_vertex'], pairs[0]['destination_vertex']) != (
                contract['source_label'], contract['destination_label']):
            raise Unsupported('Current schema does not contain the compiled producer carrier domain')
        if not any(row.get('unique_endpoints') is True and contract['relationship_type'] in row.get('types', [])
                   for row in enumeration['input'].get('constraints', {}).get('relationships', [])):
            raise Unsupported('Original producer endpoint uniqueness is no longer declared')
        compiled[sid] = current
    baseline = {'cypher': query['cypher'], 'online_commands': commands, 'requires': [],
                'pipeline_contract': 'full_request', 'source_ids': source_ids,
                'prerequisites_verified': False,
                'evidence': {'producer_execution': 'original_updates_once_per_request',
                             'original_sha256': {sid: compiled[sid]['original_sha256'] for sid in source_ids},
                             'normalized_source_sha256': {sid: compiled[sid]['normalized_source_sha256'] for sid in source_ids}}}
    selected = copy.deepcopy(baseline)
    selected['evidence']['frozen_plan'] = plan_id
    if alternative is not None:
        if (alternative.get('cost_scope') != 'whole_query_pipeline'
                or alternative.get('semantic_check') != 'rule_checked_under_declared_contracts'):
            raise Unsupported('Frozen producer alternative lacks complete request semantic scope')
        if not set(alternative['requires']) <= set(selected_candidates):
            raise Unsupported('Frozen complete request needs an index outside the selected deployment')
        proposal = _one(native_prepared.get('unpriced_pipeline_proposals', []),
                        lambda row: row['id'] == plan_id and row['query_id'] == query_id,
                        'saved native materialization proposal')
        job = _one(native_prepared.get('diagnostic_jobs', []), lambda row: row['id'] == proposal['job_id'],
                   'complete materialized consumer job')
        rendered = validate_materialized_proposal(enumeration, query, proposal, job, candidates,
                                                  accesses, compiled, source_ids)
        if set(alternative['requires']) != set(rendered['requires']):
            raise Unsupported('Frozen profile requirements differ from the current complete materialization')
        evidence = _one(online_evidence.get('materialized_alternatives', []),
                        lambda row: row['query'] == query_id and row['plan'] == plan_id,
                        'frozen complete materialized request evidence')
        if (evidence['estimate'].get('consumer_sha256') != _sha(job['cypher'])
                or evidence['estimate'].get('producer_source_ids') != []
                or _number(evidence['estimate'].get('work'), 'Frozen materialized work') != selected_cost
                or evidence['proof'] != rendered['evidence']):
            raise Unsupported('Frozen materialized request evidence differs from the current proved consumer')
        selected = {'cypher': job['cypher'], 'online_commands': [], 'requires': list(alternative['requires']),
                    'pipeline_contract': 'full_request', 'source_ids': [], 'prerequisites_verified': False,
                    'evidence': {'frozen_plan': plan_id, 'producer_execution': 'eliminated_by_complete_materialization',
                                 'static_proof': rendered['evidence'],
                                 'full_domain_presence_and_value_validation': 'unknown_until_executed',
                                 'request_result_equivalence': 'unknown_until_executed'}}
    for job in (baseline, selected):
        job['ordered'] = ordered_result(job['cypher'])
    result = {'format': 'frozen_pipeline_plan_v1', 'shared_query_id': query_id, 'plan_id': plan_id,
              'original_query_sha256': _sha(query['cypher']), 'profile_context_id': profile['context']['id'],
              'baseline': baseline, 'selected': selected,
              'baseline_schema_commands': producer_schema_commands(enumeration, source_ids, source_schema),
              'selected_schema_commands': producer_schema_commands(enumeration, selected['source_ids'], source_schema),
              'execution_policy': 'one_frozen_plan_per_shared_query', 'reselected_from_measurements': False,
              'admission_note': 'Prepared explicit requests only. Validate complete request results; static source proofs do not assert measured full-domain presence/value checks.'}
    result['fingerprint'] = _digest(result)
    return result


def instantiate_frozen_pipeline_request(plan, query, parameters, *, request_id, weight, parameter_spec=None):
    """Bind only runtime consumer parameters, preserving frozen online updates."""
    if plan.get('format') != 'frozen_pipeline_plan_v1' or plan.get('shared_query_id') != query['id']:
        raise Unsupported('Wrong frozen pipeline plan for this shared query')
    if _digest({key: value for key, value in plan.items() if key != 'fingerprint'}) != plan.get('fingerprint'):
        raise Unsupported('Frozen pipeline plan changed before parameter binding')
    if plan['original_query_sha256'] != _sha(query['cypher']):
        raise Unsupported('Original consumer changed after plan freezing')
    frequency = _number(weight, 'Request arrival weight')
    if not frequency or not isinstance(request_id, str) or not request_id:
        raise ValueError('Request ID and positive arrival weight are required')
    spec = parameter_spec or query
    if spec.get('parameter_types', {}) != query.get('parameter_types', {}):
        raise Unsupported('Parameter type declarations differ from the frozen query')
    result = {'id': request_id, 'shared_query_id': query['id'], 'weight': str(frequency),
              'parameters': copy.deepcopy(parameters), 'frozen_pipeline_fingerprint': plan['fingerprint']}
    for arm in ('baseline', 'selected'):
        job = copy.deepcopy(plan[arm])
        job.update(id=request_id, cypher=bind_query_parameters(job['cypher'], spec, parameters))
        result[arm] = job
    return result
