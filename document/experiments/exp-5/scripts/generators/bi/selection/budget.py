"""Budget admission before plan composition or physical candidate construction.

Storage row bounds are separate from query-cost point cardinalities. Byte
estimates still disclose variable-width and catalog-metadata assumptions.
Unknown sizes are deferred, never replaced by zero or measured by a FILL.
"""
import copy
import math
from fractions import Fraction
from pathlib import Path

from myscripts.estimate_bi_index_costs import (
    Statistics, estimate_plan, estimate_storage, key_labels, make_probe_input, run_probe, type_width,
)
from myscripts.estimate_native_index_costs import validate_source_layout
from myscripts.index_native_storage_model import (
    _validate_base_counts, maintenance_layout, materialized_row_bound, storage_bytes,
)
from myscripts.index_native_materialization import physical_realization, physical_source_enumeration
from .select import digest, save


POLICY = 'metadata_storage_budget_admission_v6_transactional_fill_capacity'


def budget_value(value):
    if isinstance(value, bool):
        raise ValueError('Budget must be a nonnegative integer byte count')
    try:
        number = Fraction(str(value))
        if number < 0 or number.denominator != 1:
            raise ValueError
    except (ValueError, TypeError, ZeroDivisionError) as error:
        raise ValueError('Budget must be a nonnegative integer byte count') from error
    return int(number)


def price_candidate_storage(candidate, source, statistics, schema=None):
    """Pure metadata repricing; source['rows'] remains a query-cost estimate."""
    _validate_base_counts(statistics)
    stats = Statistics(statistics)
    size = estimate_storage(candidate, source, stats)
    kind = candidate['storage']['kind']
    maintenance = maintenance_layout(candidate, schema)
    private_width = sum(type_width(column['type']) for column in maintenance['internal_columns'])
    size['bytes_per_record'] += private_width
    size['row_width_assumptions']['internal_state_bytes'] = private_width
    if kind == 'derived_edge':
        bound = materialized_row_bound(candidate, statistics)
    else:
        bound = {'rows': size['storage_records'], 'is_proven_row_bound': True,
                 'unique_graph_keys': kind == 'vertex',
                 'evidence': [{'method': 'existing_dense_carrier_slots'}],
                 'uses_measured_candidate_rows': False,
                 'changes_query_cost_cardinality': False}
    physical = storage_bytes(kind, key_labels(candidate), candidate['columns'],
        bound['rows'], stats, row_bound=bound,
        presence=bool(size['row_width_assumptions']['dense_presence_bytes']),
        relationship=candidate['storage'].get('relationship_type'),
        exact_empty_batch=kind == 'derived_edge' and not candidate['columns'],
        internal_columns=maintenance['internal_columns'], schema=schema)
    physical['maintenance_layout'] = maintenance
    branches = math.prod(len(domain) for domain in key_labels(candidate))
    ddl_count = branches * (1 if kind == 'derived_edge' else
        len(candidate['columns']) + size['row_width_assumptions']['dense_presence_bytes'])
    allowance = 4096 * max(1, ddl_count)
    physical['estimated_bytes'] += allowance - physical['shared_catalog_reserve_bytes']
    physical['shared_catalog_reserve_bytes'] = allowance
    physical['metadata_allowance_policy'] = '4 KiB per native DDL, matching deployment accounting'
    return {**size, 'storage_budget_rows': bound['rows'], 'storage_row_bound': bound,
            'estimated_bytes': physical['estimated_bytes'], 'physical_estimate': physical,
            'status': 'estimated', 'maintenance_layout': maintenance,
            'evidence': 'metadata_estimate_with_row_bound', 'is_proven_bound': False}


def reprice_candidates(enumeration, previous_estimates, statistics, schema=None):
    """Reuse archived source point estimates, without planning or execution.

    Every source/physical definition is checked before reuse. The returned
    estimates have independent budget rows and leave all old files and query
    cost statistics untouched. Missing/changed source evidence is an error.
    """
    physical = {c['id']: c for c in physical_source_enumeration(enumeration)['candidates']}
    result = {}
    for original in enumeration['candidates']:
        cid, candidate = original['id'], physical[original['id']]
        previous = previous_estimates[cid]
        if (previous.get('source_query_sha256') != digest(original['source_query']) or
                previous.get('definition_key') != original['definition_key']):
            raise ValueError('Archived source estimate differs from candidate: ' + cid)
        base = {'source_query_sha256': previous['source_query_sha256'],
                'definition_key': previous['definition_key']}
        if candidate.get('native_physical_realization'):
            if (previous.get('physical_source_query') != candidate['source_query'] or
                    previous.get('physical_definition_key') != candidate['physical_definition_key']):
                raise ValueError('Archived physical source estimate differs from candidate: ' + cid)
            base.update(physical_source_query=candidate['source_query'],
                        physical_definition_key=candidate['physical_definition_key'],
                        native_physical_realization=candidate['native_physical_realization'])
        source = {'rows': previous['estimated_source_rows']}
        result[cid] = {**base, **price_candidate_storage(candidate, source, statistics, schema)}
    return result


def estimate_candidates(enumeration, schema, statistics, probe, folder, *, timeout=300):
    """Bind source plans against metadata; no graph execution, DDL or FILL."""
    import json
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    statistics_data = json.loads(Path(statistics).read_text())
    stats = Statistics(statistics_data)
    import yaml
    schema_data = yaml.safe_load(Path(schema).read_text()) if Path(schema).is_file() else {}
    physical_enumeration = physical_source_enumeration(enumeration)
    physical_candidates = {c['id']: c for c in physical_enumeration['candidates']}
    job = make_probe_input(physical_enumeration, schema, statistics)
    job['queries'] = [q for q in job['queries'] if q['id'].startswith('candidate:')]
    # Source statistics can be large; persist the same complete source plans
    # in bounded checkpoints without repeatedly serializing them per query.
    job['checkpoint_every'] = 64
    job['include_statistics_output'] = False
    raw = run_probe(Path(probe), job, folder, 'source-storage', timeout) if job['queries'] else {
        'complete': True, 'executes_queries': False, 'queries': []}
    # run_probe can preserve a partial checkpoint after timeout/nonzero exit.
    # Never turn transport incompleteness into an apparently complete smaller
    # feasible pool by assigning unknown storage to all unvisited candidates.
    if raw.get('complete') is not True or raw.get('executes_queries') is not False:
        raise ValueError('Storage admission requires complete metadata-only source planning')
    rows = raw.get('queries')
    if not isinstance(rows, list) or any(not isinstance(row, dict) or
            not isinstance(row.get('id'), str) for row in rows):
        raise ValueError('Storage admission requires valid source query result IDs')
    requested = [query['id'] for query in job['queries']]
    returned = [row['id'] for row in rows]
    if (len(set(requested)) != len(requested) or len(set(returned)) != len(returned)
            or set(returned) != set(requested)):
        raise ValueError('Storage admission requires complete unique source query ID coverage')
    records = {q['id']: q for q in rows}

    # Each candidate's storage model reads only shared immutable inputs;
    # forked workers return (id, estimate) pairs in candidate order.
    def price(candidate):
        cid = candidate['id']
        base = {'source_query_sha256': digest(candidate['source_query']),
                'definition_key': candidate['definition_key']}
        candidate = physical_candidates[cid]
        if candidate.get('native_physical_realization'):
            base.update(physical_source_query=candidate['source_query'],
                        physical_definition_key=candidate['physical_definition_key'],
                        native_physical_realization=candidate['native_physical_realization'])
        try:
            plan = records.get('candidate:' + cid, {})
            validate_source_layout(candidate, plan)
            source = estimate_plan(plan, candidate['source_query'], stats, candidate)
            return cid, {**base, **price_candidate_storage(
                candidate, source, statistics_data, schema_data)}
        except (ValueError, KeyError, TypeError, OverflowError) as error:
            return cid, {**base, 'status': 'unknown', 'estimated_bytes': None,
                         'reason': str(error), 'is_proven_bound': False}

    from myscripts.estimate_joint_index_plans import map_queries
    candidates = enumeration['candidates']
    estimates = dict(map_queries(price, [(c,) for c in candidates], [0] * len(candidates)))
    save(folder / 'storage-estimates.json', estimates)
    return estimates


def admit(enumeration, estimates, budget_bytes):
    """Filter concrete definitions independently, then remove invalid uses.

    No subgraph-growth monotonicity is assumed: another key/value/filter choice
    for the same region can have a completely different physical footprint.
    """
    budget = budget_value(budget_bytes)
    candidates = enumeration['candidates']
    if len({c['id'] for c in candidates}) != len(candidates):
        raise ValueError('Duplicate candidate IDs')
    decisions, retained = {}, set()
    for candidate in candidates:
        cid = candidate['id']
        estimate = estimates.get(cid, {})
        if estimate and (estimate.get('source_query_sha256') != digest(candidate['source_query'])
                         or estimate.get('definition_key') != candidate['definition_key']):
            raise ValueError('Storage estimate is for a different candidate: ' + cid)
        row = {'candidate_id': cid, 'estimated_bytes': estimate.get('estimated_bytes'),
               'budget_bytes': budget, 'evidence': 'metadata_estimate', 'is_proven_bound': False}
        source_binding = candidate.get('validation', {}).get('source_binding')
        if source_binding in ('failed', 'pending'):
            row.update(status='source_binding_unavailable',
                       reason='Candidate source/FILL validation is ' + source_binding)
            decisions[cid] = row
            continue
        physical_candidate, transform = physical_realization(
            candidate, constraints=enumeration.get('input', {}).get('constraints', {}))
        if estimate and transform is not None and (
                estimate.get('physical_source_query') != physical_candidate['source_query'] or
                estimate.get('physical_definition_key') != physical_candidate['physical_definition_key']):
            raise ValueError('Storage estimate predates the native physical representation: ' + cid)
        if budget == 0:
            row.update(status='budget_exceeded', reason='native carrier has positive allocation overhead')
        elif estimate.get('status') != 'estimated':
            row.update(status='budget_unknown', reason=estimate.get('reason', 'Missing storage estimate'))
        else:
            size = budget_value(estimate['estimated_bytes'])
            if size == 0:
                raise ValueError('Native storage estimate must include allocation overhead: ' + cid)
            row['status'] = 'budget_exceeded_estimate' if size > budget else 'admitted_estimate'
            if size <= budget:
                retained.add(cid)
        decisions[cid] = row
    # A physical definition that requires a rejected definition cannot survive.
    while True:
        removed = {c['id'] for c in candidates if c['id'] in retained and
                   not set(c.get('requires', [])).issubset(retained)}
        if not removed:
            break
        for cid in removed:
            decisions[cid].update(status='dependency_unavailable')
        retained -= removed
    # Filter before one deep copy (a single memo keeps shared references);
    # copying excluded definitions and the dropped workload was wasted work.
    pruned = {}
    for key, value in enumeration.items():
        if key == 'candidates':
            value = [c for c in value if c['id'] in retained]
        elif key == 'uses':
            value = [u for u in value if set(u['candidate_ids']) <= retained]
        elif key == 'conflicts' and value:
            value = [group for group in value if set(group) <= retained]
        elif key == 'candidate_workload':
            continue
        pruned[key] = value
    pruned.setdefault('uses', [])
    result = copy.deepcopy(pruned)
    audit = {'policy': POLICY, 'budget_bytes': budget, 'input_candidates': len(candidates),
        'admitted_candidates': len(retained), 'decisions': decisions,
        'excluded_candidates': len(candidates) - len(retained),
        'executes_queries': False, 'executes_ddl': False,
        'pruning_scope': 'individual physical definition; no descendant or interface pruning',
        'completeness': 'relative_to_estimated_storage; unknown sizes deferred',
        'hard_storage_bound': False}
    result['budget_admission'] = audit
    return result, audit


def require_deployment_budget(identifiers, storage, budget_bytes):
    """Reject an unaffordable/unknown selection before creating a database clone."""
    budget = budget_value(budget_bytes)
    selected = set(identifiers)
    if selected - storage.keys():
        raise ValueError('Deployment contains candidates with unknown storage')
    total = sum(budget_value(storage[c]['value']) for c in selected)
    if total > budget:
        raise ValueError(f'Deployment budget_exceeded: {total} > {budget} bytes')
    return total
