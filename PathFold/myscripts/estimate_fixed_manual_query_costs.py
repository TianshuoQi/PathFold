#!/usr/bin/env python3
"""Metadata-only query-cost comparison for an already fixed original manual set.

No database path, execution runner, DDL, FILL, or elapsed-time samples are used.
The 17 original physical units are retained even when a query uses its baseline.
"""
import argparse
import copy
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sys

import yaml

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from selection.coverage import (model_metadata, require_model_identity, require_logical_batch_model,
                                fingerprint as model_fingerprint)
from myscripts.index_statistics_cost_model import COST_MODEL_VERSION

if __package__:
    from .estimate_bi_index_costs import Statistics, UNIT, dump, estimate_plan, run_probe, runtime_validation
    from .estimate_fixed_manual_storage import prepare_catalog, install_derived_statistics, verify_catalog_sources, fingerprint
    from .evaluate_index_candidates import inventory
    from .index_online_request_costs import estimate_complete_request
    from .measure_index_runtime import EngineGuard
else:
    from estimate_bi_index_costs import Statistics, UNIT, dump, estimate_plan, run_probe, runtime_validation
    from estimate_fixed_manual_storage import prepare_catalog, install_derived_statistics, verify_catalog_sources, fingerprint
    from evaluate_index_candidates import inventory
    from index_online_request_costs import estimate_complete_request
    from measure_index_runtime import EngineGuard


def read(path):
    return json.loads(Path(path).read_text())


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def text_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def prepare_metadata(catalog, storage, raw_schema, raw_statistics):
    """Install all original carriers, using independent original source estimates."""
    if storage.get('catalog_sha256') != fingerprint(catalog):
        raise ValueError('Original fixed storage belongs to another manual catalog')
    schema, specs, order = prepare_catalog(catalog, raw_schema)
    if set(specs) != set(storage['fixed_candidate_ids']) or set(specs) != set(storage['storage']):
        raise ValueError('Every original fixed build unit needs its own source/storage estimate')
    statistics = copy.deepcopy(raw_statistics)
    increments = []
    for cid in order:
        spec = specs[cid]
        previous = storage['specifications'][cid]
        if (spec['source_sha256'] != previous['source_sha256'] or
                spec['definition_sha256'] != previous['definition_sha256']):
            raise ValueError('Original materialization definition changed: ' + cid)
        size = storage['storage'][cid]
        install_derived_statistics(spec, size, schema, statistics)
        if spec['kind'] == 'derived_edge':
            increments.append({'candidate_id': cid, 'table': spec['table'],
                'rows': size['estimated_materialized_rows'],
                'source_query_sha256': spec['source_sha256']})
    if sum(v['estimated_bytes'] for v in storage['storage'].values()) != storage['fixed_set_estimated_bytes']:
        raise ValueError('Original fixed storage sum differs')
    return schema, statistics, increments


def query_report(shared, plans, statistics, profile, frequencies):
    """One fixed shared read plan or original baseline, never per-parameter minima."""
    require_logical_batch_model(statistics)
    if (statistics.get('selection_statistics', {}).get('version') == 1
            and model_metadata(profile).get('cost_model_version') != COST_MODEL_VERSION):
        raise ValueError('Cost-model version differs; reprice manual and baseline costs together')
    rows, evidence = {}, {}
    model = profile['context']['request_model']
    for item in shared:
        qid = item['query_id']
        baseline_quantity = profile['query_costs'][qid]['baseline']
        if baseline_quantity.get('unit') != UNIT:
            raise ValueError('Baseline and manual read must share estimated_row_work units')
        value = baseline_quantity.get('value')
        baseline = Fraction(str(value)) if value is not None else None
        selected, error, complete_request = None, None, None
        try:
            if item['selected'].get('online_commands'):
                raise ValueError('Retained manual online producer requires explicit complete-request costing')
            estimate = estimate_plan(plans.get(qid, {}), item['selected']['cypher'], Statistics(statistics).for_query(qid))
            selected = Fraction(estimate['work'])
            if item['baseline'].get('online_commands'):
                if not item['selected'].get('requires') or item.get('pipeline_contract') != 'full_request':
                    raise ValueError('Producer elimination requires a declared full materialized manual consumer')
            # The common online profile charges consumer dispatch for ordinary
            # reads too. Apply the same wrapper to every shared request.
            complete_request = estimate_complete_request({
                'cypher_sha256': text_hash(item['selected']['cypher']), 'cost_unit': UNIT,
                'work': str(selected), 'scope': 'complete_consumer'}, [], model, expected_source_ids=[])
            selected = Fraction(complete_request['work'])
            evidence[qid] = {'consumer': estimate, 'complete_request': complete_request,
                             'query_sha256': text_hash(item['selected']['cypher'])}
        except (ValueError, KeyError, TypeError) as failure:
            error = str(failure)
        # Unknown rewritten cost remains visible; the known original baseline is
        # an executable conservative fallback, not an imputed zero improvement.
        if baseline is None:
            chosen, choice = selected, 'manual_read' if selected is not None else 'unknown'
        elif selected is None or not item['read_requires'] or baseline <= selected:
            chosen, choice = baseline, 'original_baseline'
        else:
            chosen, choice = selected, 'manual_read'
        weight = Fraction(frequencies[qid])
        benefit = baseline - chosen if baseline is not None and chosen is not None else None
        rows[qid] = {'template_id': item['template_id'], 'frequency_per_second': str(weight),
            'baseline_cost': str(baseline) if baseline is not None else None,
            'manual_read_cost': str(selected) if selected is not None else None,
            'chosen_cost': str(chosen) if chosen is not None else None, 'choice': choice,
            'benefit_per_request': str(benefit) if benefit is not None else None,
            'weighted_baseline_work': str(weight * baseline) if baseline is not None else None,
            'weighted_manual_read_work': str(weight * selected) if selected is not None else None,
            'weighted_selected_work': str(weight * chosen) if chosen is not None else None,
            'weighted_benefit': str(weight * benefit) if benefit is not None else None,
            'read_requires': item['read_requires'], 'retained_dependency_closure': item['retained_dependency_closure'],
            'original_policy_origin': item['origin'], 'manual_read_unknown_reason': error,
            'unknown_read_cost_imputed': False, 'baseline_quantity': baseline_quantity,
            'cost_scope': 'whole_query_pipeline' if item['baseline'].get('online_commands') else 'whole_query',
            'model_assumptions': item.get('required_contracts', [])}
    def total(key):
        return None if any(r[key] is None for r in rows.values()) else str(sum((Fraction(r[key]) for r in rows.values()), Fraction()))
    baseline_total, selected_total = total('weighted_baseline_work'), total('weighted_selected_work')
    benefit_total = total('weighted_benefit')
    complete = baseline_total is not None and selected_total is not None
    ratio = Fraction(baseline_total) / Fraction(selected_total) if complete and Fraction(selected_total) else None
    return {'query_costs': rows, 'weighted_baseline_work_per_second': baseline_total,
        'weighted_frozen_manual_read_work_per_second': total('weighted_manual_read_work'),
        'weighted_selected_work_per_second': selected_total, 'weighted_benefit_per_second': benefit_total,
        'estimated_work_reduction_ratio': str(ratio) if ratio is not None else None,
        'estimated_work_reduction_percent': str(100 * Fraction(benefit_total) / Fraction(baseline_total))
            if benefit_total is not None and Fraction(baseline_total) else None,
        'status': 'estimated_with_unknown_manual_reads' if complete and any(r['manual_read_unknown_reason'] for r in rows.values())
            else ('estimated' if complete else 'needs_cost_data'),
        'unknown_manual_reads': [qid for qid, row in rows.items() if row['manual_read_unknown_reason']],
        'unknown_baselines': [qid for qid, row in rows.items() if row['baseline_cost'] is None],
        'unknown_chosen_costs': [qid for qid, row in rows.items() if row['chosen_cost'] is None]}, evidence


def estimate_manual(args):
    folder = Path(args.output)
    folder.mkdir(parents=True, exist_ok=True)
    paths = {name: Path(getattr(args, name)).resolve() for name in
        ('catalog', 'storage', 'policy', 'enumeration', 'baseline_profile', 'schema', 'statistics')}
    catalog, storage, policy, enumeration, profile = (read(paths[name]) for name in
        ('catalog', 'storage', 'policy', 'enumeration', 'baseline_profile'))
    raw_statistics = read(paths['statistics'])
    require_logical_batch_model(raw_statistics)
    if raw_statistics.get('selection_statistics', {}).get('version') == 1:
        require_model_identity(profile, raw_statistics, COST_MODEL_VERSION)
    integrity = verify_catalog_sources(catalog)
    if policy.get('subset_selection_performed') is not False or policy['catalog_sha256'] != fingerprint(catalog):
        raise ValueError('Expected frozen original manual catalog, without subset optimization')
    if sorted(policy['selected']) != sorted(storage['fixed_candidate_ids']) or len(policy['selected']) != 17:
        raise ValueError('Expected all original 17 fixed units, not a normalized or reduced deployment')
    for field, key in (('schema', 'schema_sha256'), ('statistics', 'statistics_sha256')):
        if file_hash(paths[field]) != storage[key]:
            raise ValueError('Raw ' + field + ' differs from original storage cardinality context')
    if profile.get('cost_unit') != UNIT or profile['context']['cost_model'] != 'native-row-work-with-explicit-online-operations-v1':
        raise ValueError('Require the common complete online-request estimated-row-work profile')
    baseline_software_path = paths['baseline_profile'].with_name('software-inputs.json')
    baseline_software = read(baseline_software_path)
    common_names=['estimate_bi_index_costs.py','index_online_request_costs.py']
    if profile['context'].get('data_statistics_used'):
        common_names+=['index_statistics_cost_model.py','index_native_storage_model.py','index_stage_statistics.py',
                       'index_execution_costs.py','index_execution_boundaries.py']
    for name in common_names:
        if baseline_software.get(name) != file_hash(Path(__file__).with_name(name)):
            raise ValueError('Common baseline and manual cost-model software differ: ' + name)
    paths['baseline_software'] = baseline_software_path
    shared = policy['policies']
    queries = {q['id']: q for q in enumeration['input']['queries']}
    ids = {q['query_id'] for q in shared}
    if len(ids) != 22 or ids != set(profile['query_costs']):
        raise ValueError('Exactly the same 22 shared business queries must be retained')
    for item in shared:
        if item['baseline']['cypher'] != queries[item['query_id']]['cypher']:
            raise ValueError('Manual and common baseline request texts differ: ' + item['query_id'])
        if not set(item['retained_dependency_closure']) <= set(policy['selected']):
            raise ValueError('Manual query dependency is absent from fixed deployment')
    _, workload, counts, _, _, _ = inventory(enumeration)
    if set(workload) != ids:
        raise ValueError('Enumeration workload differs from original manual shared policies')
    window = Fraction(str(profile['history_window_seconds']))
    if window != Fraction(str(policy['history_window_seconds'])) or window <= 0:
        raise ValueError('History observation window differs')
    frequencies = {qid: counts[qid] / window for qid in ids}
    schema, statistics, increments = prepare_metadata(catalog, storage,
        yaml.safe_load(paths['schema'].read_text()), raw_statistics)
    schema_path, stats_path = folder / 'original-manual-schema.yaml', folder / 'original-manual-statistics.json'
    schema_path.write_text(yaml.safe_dump(schema, sort_keys=False))
    dump(stats_path, statistics)
    probe = Path(args.probe).resolve()
    guard = EngineGuard(probe)
    job = {'schema': str(schema_path.resolve()), 'stats_path': str(stats_path.resolve()),
        'planner_engine_digest': guard.digest,
        'queries': [{'id': item['query_id'], 'cypher': item['selected']['cypher'],
                     'parameter_types': queries[item['query_id']].get('parameter_types', {})} for item in shared]}
    from myscripts.index_execution_costs import execution_job
    job['queries'] = [execution_job(item, item['id'], statistics) for item in job['queries']]
    raw = run_probe(probe, job, folder, 'metadata', args.timeout, args.reuse)
    guard.verify(full=True)
    plans = {p['id']: p for p in raw.get('queries', [])}
    result, evidence = query_report(shared, plans, statistics, profile, frequencies)
    identity = model_metadata(profile)
    # Manual query plans and candidate coverage are a separate supplied pool.
    # Share only the common cost/statistics identity, then fingerprint its own
    # complete plans and preserve the original profile as provenance.
    result.update({key: copy.deepcopy(identity[key]) for key in
        ('cost_model_version', 'statistics_schema_version', 'statistics_fingerprint', 'model_context')
        if key in identity})
    result.update(plan_fingerprint=model_fingerprint({'plans': raw, 'shared': shared}),
        model_provenance={'baseline_model': identity, 'planner_engine_digest': guard.digest},
        cost_coverage={'complete': not result['unknown_manual_reads'] and not result['unknown_baselines'],
            'scope': 'all_supplied_manual_baselines_and_complete_plans',
            'unknown_manual_reads': result['unknown_manual_reads'], 'unknown_baselines': result['unknown_baselines']})
    result.update(format='fixed_original_manual_query_estimates_v1', cost_unit=UNIT,
        objective_unit=UNIT + '/second', shared_query_count=len(ids), fixed_build_units=len(policy['selected']),
        selected=policy['selected'], fixed_set_estimated_bytes=storage['fixed_set_estimated_bytes'],
        subset_selection_performed=False, per_query_original_baseline_allowed=True,
        cost_method='estimate_plan plus common estimate_complete_request for every complete consumer, including ordinary reads',
        cost_context=profile['context'], source_integrity=integrity,
        common_cost_model_software_verified=True,
        historical_executions=str(sum(counts[qid] for qid in ids)), history_window_seconds=str(window),
        total_frequency_per_second=str(sum(frequencies.values())),
        parameter_distribution='One parameter-agnostic logical plan per shared query, weighted by all observed historical arrivals; not per-parameter runtime means',
        runtime_validation=runtime_validation(), validation={'executes_database_queries': False,
            'executes_ddl': False, 'executes_fill': False, 'reads_runtime_cost_samples': False,
            'automatic_candidates_used_for_manual_plans': False},
        metadata={'derived_statistics_increments': increments, 'planner_engine_digest': guard.digest,
            'inputs': {name: {'path': str(path), 'sha256': file_hash(path)} for name, path in paths.items()},
            'software': {name: file_hash(Path(__file__).with_name(name)) for name in
                ('estimate_fixed_manual_query_costs.py', 'estimate_bi_index_costs.py',
                 'estimate_fixed_manual_storage.py', 'index_online_request_costs.py',
                 'index_statistics_cost_model.py', 'index_native_storage_model.py', 'index_stage_statistics.py',
                 'index_execution_costs.py', 'index_execution_boundaries.py')}},
        limitations=['Uncalibrated logical work; these ratios are not measured or predicted elapsed-time speedups.',
            'Original source cardinalities and default-valued dense properties retain the original fixed storage assumptions.',
            'Every original manual build unit stays charged; baseline fallback changes a query plan, not the deployed set.',
            'The fixed original read policies are not an exhaustive search of all possible reads from this catalog.',
            'A missing manual read estimate remains unknown even if a known original baseline can be used.'])
    dump(folder / 'cost-evidence.json', evidence)
    dump(folder / 'report.json', result)
    lines = ['# Original fixed manual17: estimated query work', '',
        'Cost unit: estimated_row_work. This is metadata planning only, not elapsed-time measurement.', '',
        'Fixed original storage: ' + str(result['fixed_set_estimated_bytes']) + ' bytes; all 17 build units remain deployed.', '',
        '| Shared query | Original complete cost | Manual read cost | Chosen plan | Selected cost | Benefit / second |',
        '|---|---:|---:|---|---:|---:|']
    for qid, row in result['query_costs'].items():
        lines.append('| ' + qid + ' | ' + ' | '.join(str(row[k]) if row[k] is not None else 'unknown'
            for k in ('baseline_cost', 'manual_read_cost', 'choice', 'chosen_cost', 'weighted_benefit')) + ' |')
    lines += ['', 'Weighted original work / second: ' + str(result['weighted_baseline_work_per_second']),
        'Weighted selected work / second: ' + str(result['weighted_selected_work_per_second']),
        'Weighted original frozen read work / second before baseline fallback: ' + str(result['weighted_frozen_manual_read_work_per_second']),
        'Weighted benefit / second: ' + str(result['weighted_benefit_per_second']),
        'Estimated work ratio: ' + str(result['estimated_work_reduction_ratio']), '',
        'Unknown manual reads: ' + str(result['unknown_manual_reads']), '', *result['limitations']]
    (folder / 'report.md').write_text('\n'.join(lines) + '\n')
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('catalog', 'storage', 'policy', 'enumeration', 'baseline-profile', 'schema', 'statistics', 'output'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--probe', default='build/examples/cpp/estimate_index_queries')
    parser.add_argument('--timeout', type=int, default=300)
    parser.add_argument('--reuse', action='store_true')
    args = parser.parse_args(argv)
    Path(args.output).mkdir(parents=True, exist_ok=True)
    dump(Path(args.output) / 'command.json', {'argv': [sys.executable, *sys.argv], 'cwd': str(Path.cwd()),
         'metadata_only': True, 'executes_database_queries': False})
    result = estimate_manual(args)
    print(json.dumps({k: result[k] for k in ('status', 'shared_query_count', 'fixed_build_units',
        'weighted_baseline_work_per_second', 'weighted_selected_work_per_second',
        'weighted_benefit_per_second', 'estimated_work_reduction_ratio', 'unknown_manual_reads')}))
    return 0 if result['status'] == 'estimated' else 2


if __name__ == '__main__':
    sys.exit(main())
