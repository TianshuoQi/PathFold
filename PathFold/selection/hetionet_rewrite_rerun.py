"""Remeasure the frozen Hetionet selections with a corrected rewrite engine.

Reuse completed materializations and selection certificates explicitly, never
cross-engine timing caches. All measurements use fresh owned read-only clones.
"""
import argparse
import csv
import json
import os
from pathlib import Path
import shutil

from .hetionet_implicit_campaign import (ROOT, database_snapshot, event, file_hash,
    immutable, measure, report, require_snapshot, targets, workload)
from .select import digest, save
from myscripts.measure_index_runtime import EngineGuard, clone_owned_database


def read(path):
    return json.loads(Path(path).read_text())


def clone_checked(source, destination, expected):
    require_snapshot(source, expected)
    marker = destination.parent / 'clone-complete.json'
    if marker.exists():
        record = read(marker)
        if record['source'] != str(source) or record['source_snapshot'] != expected:
            raise ValueError('Clone provenance changed: ' + str(marker))
        require_snapshot(destination, record['clone_snapshot'])
        return record
    if destination.exists():
        raise ValueError('Incomplete clone requires a fresh destination: ' + str(destination))
    destination.parent.mkdir(parents=True, exist_ok=True)
    clone_owned_database(source, destination, 'Reuse completed Hetionet materialization; fresh corrected-engine timings')
    actual = database_snapshot(destination)
    # cp -a preserves the contents and timestamps of all graph/catalog files.
    ignored = {'.index-runtime-sandbox', 'neugdb.lock'}
    if [r for r in actual if r[0] not in ignored] != [r for r in expected if r[0] not in ignored]:
        raise ValueError('Cloned graph/catalog snapshot differs from source')
    require_snapshot(source, expected)
    record = {'source': str(source), 'source_snapshot': expected, 'clone_snapshot': actual}
    save(marker, record)
    return record


def compare_signatures(result, oracle):
    if set(result['queries']) != set(oracle['queries']):
        raise ValueError('Result query set differs from historical oracle')
    for qid, row in result['queries'].items():
        if list(row['signature']) != list(oracle['queries'][qid]['signature']):
            raise ValueError('Result differs from historical no-index oracle: ' + qid)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--root', type=Path, required=True)
    args = parser.parse_args(argv)
    source, root = args.source.resolve(), args.root.resolve()
    prior = source / 'metadata-reserve'
    root.mkdir(parents=True, exist_ok=True)
    runner = root / 'engine/benchmark_index_queries'
    os.environ['LD_LIBRARY_PATH'] = str(runner.parent) + (':' + os.environ['LD_LIBRARY_PATH'] if os.environ.get('LD_LIBRARY_PATH') else '')
    guard = EngineGuard(runner)
    if root / 'engine/libneug.so' not in guard.paths:
        raise ValueError('Runner did not resolve the frozen corrected library')
    model_validation = read(root / 'model-validation/report.json')
    if (model_validation['status'] != 'passed'
            or not model_validation['old_optimality_certificates_reusable_for_same_finite_model']
            or file_hash(root / 'engine/libneug.so') not in model_validation['engine_files_sha256'].values()):
        raise ValueError('Current engine model validation is required before reusing selections')
    old = read(prior / 'results.json')
    if len(old['results']) != 20 or any(r['status'] != 'passed' for r in old['results']):
        raise ValueError('Expected the completed final storage-calibrated round')
    for path, expected in read(prior / 'selection-complete.json')['files_sha256'].items():
        if file_hash(path) != expected:
            raise ValueError('Historical selection evidence changed: ' + path)
    cfg = {**old['configuration'], 'runner': str(runner), 'engine_digest': guard.digest,
        'source_campaign': str(source), 'source_final_round': str(prior),
        'rerun_scope': 'fresh_baseline_and_original_queries_on_all_unique_selected_sets',
        'materializations_reused': True, 'timing_samples_reused_from_old_engine': False,
        'storage_evidence': 'historical_completed_build_positive_allocated_growth_plus_DDL_reserve'}
    require_snapshot(Path(cfg['database']), cfg['database_snapshot'])
    if file_hash(cfg['history']) != cfg['history_sha256']:
        raise ValueError('Workload history changed')
    queries = workload(Path(cfg['history']))
    if queries != read(source / 'workload.json'):
        raise ValueError('Original query text/frequencies changed')
    immutable(root / 'experiment.json', cfg)
    immutable(root / 'workload.json', queries)
    frozen = [source / 'plans/native-builds.json', source / 'plans/prepared.json',
        source / 'plans/native-enumeration.json', prior / 'problem.json',
        prior / 'storage-adjustments.json', prior / 'results.json',
        source / 'baseline/validated.json', prior / 'selection-complete.json',
        Path(__file__), ROOT / 'selection/hetionet_implicit_campaign.py',
        ROOT / 'myscripts/index_runtime_batches.py', ROOT / 'myscripts/measure_index_runtime.py',
        ROOT / 'selection/indexed.py', root / 'engine/snapshot.json', root / 'model-validation/report.json']
    immutable(root / 'reuse-manifest.json', {'source_file_sha256': {str(p): file_hash(p) for p in frozen},
        'reused': ['candidate_definitions', 'complete_plan_model_validated_on_current_engine',
            'selections_and_OPT_certificates_validated_for_same_model', 'completed_materializations',
            'completed_build_storage_evidence', 'historical_result_signatures_as_oracle'],
        'remeasured': ['baseline', 'all_unique_nonempty_selected_sets'],
        'runtime_input': 'original query only; all selected indexes READY; no allowlist or explicit combination plan'})
    for name in ['selections']:
        if not (root / name).exists():
            shutil.copytree(prior / name, root / name)
    builds = read(source / 'plans/native-builds.json')
    oracle = read(source / 'baseline/validated.json')
    base_source = source / 'prepare/base-db'
    base = root / 'baseline/database'
    clone_checked(base_source, base, read(source / 'prepare/base-db-snapshot.json'))
    event('baseline_started')
    baseline = measure(cfg, base, root / 'baseline', queries, guard, {})
    compare_signatures(baseline, oracle)
    event('baseline_completed', weighted_total_seconds=baseline['weighted_total_ms'] / 1000)
    rows, results = [], {'no-index': baseline}
    for old_row in old['results']:
        cid, selected = old_row['configuration_id'], old_row.get('selected', [])
        budget, method = old_row['budget_bytes'], old_row['method']
        decision = read(prior / 'selections' / str(budget) / method / 'deployment-selection.json')
        if sorted(selected) != sorted(decision['selected']):
            raise ValueError('Selected set differs from certified decision')
        if selected and cid != digest(sorted(selected))[:20]:
            raise ValueError('Configuration ID differs from selected set')
        folder = root / 'configurations' / cid if selected else root / 'baseline'
        if cid not in results:
            old_folder = Path(old_row['configuration_path'])
            deployment = read(old_folder / 'build-complete.json')
            prior_selected = read(old_folder / 'selected.json')
            if (sorted(deployment['selected']) != sorted(selected)
                    or prior_selected['selected'] != sorted(selected)
                    or prior_selected['engine_digest'] != old['configuration']['engine_digest']
                    or prior_selected['builds_sha256'] != digest({c: builds[c] for c in selected})):
                raise ValueError('Historical build selection/definition identity changed')
            if (deployment['storage_bytes'] != old_row['actual_storage_bytes']
                    or deployment['storage_bytes'] != sum(v['value'] for v in deployment['storage'].values())
                    or deployment['storage_bytes'] > budget):
                raise ValueError('Historical completed build exceeds budget or has inconsistent storage')
            clone_checked(old_folder / 'database', folder / 'database', deployment['database_snapshot'])
            immutable(folder / 'reuse.json', {'source_configuration': str(old_folder),
                'build_complete_sha256': file_hash(old_folder / 'build-complete.json'),
                'selected': selected, 'actual_storage_bytes': deployment['storage_bytes'],
                'original_materialization_engine_digest': prior_selected['engine_digest'],
                'measurement_engine_digest': guard.digest, 'builds_sha256': prior_selected['builds_sha256']})
            event('configuration_started', configuration_id=cid, budget_bytes=budget,
                  method=method, selected_count=len(selected))
            result = measure(cfg, folder / 'database', folder / 'measurements', queries, guard,
                             targets(builds, selected), baseline=baseline)
            compare_signatures(result, oracle)
            require_snapshot(old_folder / 'database', deployment['database_snapshot'])
            results[cid] = result
            event('configuration_completed', configuration_id=cid,
                  weighted_total_seconds=result['weighted_total_ms'] / 1000)
        result = results[cid]
        row = {k: old_row[k] for k in ['budget_bytes', 'method', 'selected_count',
            'estimated_storage_bytes', 'actual_storage_bytes', 'model_gain_ratio_to_opt',
            'model_complete_plan_cost', 'selection_wall_seconds', 'build_wall_seconds', 'configuration_id']}
        row.update(status='passed', selected=selected, configuration_path=str(folder),
            weighted_total_seconds=result['weighted_total_ms'] / 1000,
            weighted_average_ms=result['weighted_total_ms'] / 100000,
            speedup=baseline['weighted_total_ms'] / result['weighted_total_ms'],
            queries_with_selected_target_in_plan=result['queries_with_selected_target_in_plan'],
            validated_queries=result['validated_queries'], materialization_reused=True,
            timing_reused_from_old_engine=False, historical_configuration_path=old_row['configuration_path'],
            historical_weighted_total_seconds=old_row['weighted_total_seconds'])
        if row['actual_storage_bytes'] > budget:
            raise ValueError('Shared configuration exceeds this budget')
        rows.append(row)
        report(root, cfg, rows, baseline)
    query_rows = []
    for row in rows:
        for qid, query in results[row['configuration_id']]['queries'].items():
            query_rows.append({'budget_bytes': row['budget_bytes'], 'method': row['method'],
                'configuration_id': row['configuration_id'], 'query_id': qid, 'count': query['count'],
                'median_ms': query['median_ms'], 'weighted_seconds': query['count'] * query['median_ms'] / 1000,
                'used_candidates': ';'.join(query['plan_mentions_selected_candidates']),
                'matches_historical_oracle': True})
    with (root / 'query-results.csv').open('w') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(query_rows[0]))
        writer.writeheader()
        writer.writerows(query_rows)
    guard.verify(full=True)
    require_snapshot(Path(cfg['database']), cfg['database_snapshot'])
    require_snapshot(base_source, read(source / 'prepare/base-db-snapshot.json'))
    save(root / 'measurement-complete.json', {'status': 'passed', 'rows': len(rows),
        'unique_configurations': len(results), 'unique_query_measurements': sum(r['validated_queries'] for r in results.values()),
        'warmup_samples': sum(len(r['queries']) for r in results.values()),
        'timed_samples': sum(len(r['queries']) * cfg['runs'] for r in results.values()),
        'all_results_match_historical_baseline': True, 'all_actual_storage_within_budget': True,
        'engine_digest': guard.digest, 'model_validation_passed': True})
    event('measurement_completed', unique_configurations=len(results), rows=len(rows))


if __name__ == '__main__':
    main()
