"""Fresh execution evidence for independently selected LSQB catalogs.

Prediction differences are recorded, not used as prices or silently treated as
semantic failures. Incorrect results and budget violations still stop the run.
"""
import csv
from pathlib import Path

from . import hetionet_implicit_campaign as campaign
from .hetionet_cost_choice_experiment import runtime_cost_audit
from .hetionet_generated_validation import runtime_implicit_comparison
from .hetionet_rewrite_rerun import clone_checked
from .lsqb_implicit_experiment import HISTORIES, weighted_seconds, read
from .select import METHODS, digest, save
from .runtime_statistics_policy import verify_policy
from myscripts.index_runtime_batches import IMPLICIT_INDEX_REWRITE_POLICY
from myscripts.measure_index_runtime import EngineGuard


def measure(experiment):
    """Never call a selector, edit its model, or reuse historical timings."""
    root, source = experiment.root, experiment.source
    selected_state = read(root / 'selection-complete.json')
    validation = read(root / 'validation-complete.json')
    if (selected_state['status'] != 'passed' or validation['status'] != 'compiled_all_selected_catalogs'
            or validation['model_modified'] is not False or validation['selections_modified'] is not False
            or validation['alignment_sha256'] != campaign.file_hash(Path(validation['alignment']))):
        raise ValueError('Require completed independent selection and unchanged-model development validation')
    problem = read(selected_state['common_problem'])
    summary = read(selected_state['summary'])
    observations = experiment.catalogs({tuple(row['selected']): set(experiment.queries) for row in summary},
                                      'selected-plans')
    runner = experiment.library / 'benchmark_index_queries'
    guard = EngineGuard(runner)
    source_cfg = read(source / 'experiment.json')
    cfg = {**source_cfg, 'runner': str(runner), 'engine_digest': guard.digest,
        'methods': list(METHODS.values()), 'histories': list(HISTORIES), 'manual_reference': None,
        'runs': 5, 'warmup': 1, 'query_timeout_seconds': max(source_cfg['timeout'], 2 * experiment.args.timeout),
        'build_timeout_seconds': source_cfg['build_timeout'], 'rewrite_policy': IMPLICIT_INDEX_REWRITE_POLICY,
        'measurement_policy': 'fresh_original_queries_then_frequency_weighting',
        'cost_model_version': 'execution-work-v2', 'manifest_sha256': campaign.file_hash(root / 'manifest.json'),
        'runtime_costs_used_to_reselect': False, 'historical_timing_samples_reused': False,
        'runtime_statistics_policy': experiment.statistics_policy,
        'statistics_collection_limits': verify_policy(experiment.statistics_policy)}
    campaign.immutable(root / 'experiment.json', cfg)
    base, source_database = root / 'baseline/database', Path(source_cfg['database'])
    clone_checked(source_database, base, source_cfg['database_snapshot'])
    queries = [{**query, 'model_query_id': qid, 'count': experiment.histories['uniform']['counts'][qid]}
               for qid, query in sorted(experiment.queries.items())]
    baseline = campaign.measure(cfg, base, root / 'baseline', queries, guard, {})
    direct_audits = {'no-index': runtime_cost_audit(problem, [], baseline)}
    implicit_audits = {'no-index': runtime_implicit_comparison(observations, [], baseline)}
    rows, measured = [], {}
    for item in sorted(summary, key=lambda row: (row['budget_bytes'], row['history'], row['method'])):
        selected, budget = sorted(item['selected']), item['budget_bytes']
        cid = digest(selected)[:20] if selected else 'no-index'
        if selected and cid not in measured:
            campaign.event('materialize_and_measure', configuration=cid, budget_bytes=budget, indexes=len(selected))
            folder = root / 'configurations' / cid
            database, deployment = campaign.deploy(cfg, base, experiment.builds, selected, folder, budget, guard)
            result = campaign.measure(cfg, database, folder / 'measurements', queries, guard,
                campaign.targets(experiment.builds, selected), baseline=baseline)
            measured[cid] = result, deployment
            direct_audits[cid] = runtime_cost_audit(problem, selected, result)
            implicit_audits[cid] = runtime_implicit_comparison(observations, selected, result)
        result, deployment = measured[cid] if selected else (baseline, {'storage_bytes': 0, 'build_wall_seconds': 0})
        if deployment['storage_bytes'] > budget:
            raise ValueError('Actual storage exceeds Budget; fix storage for all methods in a new round')
        history = item['history']
        total = weighted_seconds(result, experiment.histories[history]['counts'])
        rows.append({**item, 'status': 'passed', 'configuration_id': cid,
            'configuration_path': str(root / 'configurations' / cid if selected else root / 'baseline'),
            'actual_storage_bytes': deployment['storage_bytes'], 'weighted_total_seconds': total,
            'weighted_average_ms': total / 100, 'speedup': weighted_seconds(baseline, experiment.histories[history]['counts']) / total,
            'validated_queries': result['validated_queries'],
            'queries_with_selected_target_in_plan': result['queries_with_selected_target_in_plan'],
            'build_wall_seconds': deployment['build_wall_seconds']})
        save(root / 'results.json', dict(configuration=cfg, histories=experiment.histories, results=rows))
        save(root / 'runtime-model-cost-audit.json', dict(generated_model_vs_runtime=direct_audits,
            implicit_metadata_vs_runtime=implicit_audits, runtime_costs_used_to_reselect=False))
    experiment.verify_inputs()
    guard.verify(full=True)
    campaign.require_snapshot(source_database, source_cfg['database_snapshot'])
    unique = [baseline] + [pair[0] for pair in measured.values()]
    save(root / 'measurement-complete.json', dict(status='passed_correct_query_measurements',
        method_budget_cases=len(rows), unique_catalogs=len(unique),
        validated_query_cases=sum(row['validated_queries'] for row in rows),
        executed_samples=sum(len(q['samples']) for result in unique for q in result['queries'].values()),
        all_typed_results_match_baseline=True, all_actual_storage_within_budget=True,
        all_opened_database_scores_equal_generated_model=all(a['all_costs_equal'] for a in direct_audits.values()),
        all_opened_database_scores_equal_implicit_metadata=all(a['all_costs_equal'] for a in implicit_audits.values()),
        universal_semantic_equivalence_of_all_generated_plans='not_claimed',
        historical_timing_samples_reused=False, runtime_costs_used_to_reselect=False,
        evidence_sha256={str(p): campaign.file_hash(p) for p in
            (root / 'results.json', root / 'runtime-model-cost-audit.json', root / 'selection-complete.json',
             root / 'validation-complete.json')}))
    with (root / 'results.csv').open('w') as stream:
        fields = ['history', 'budget_bytes', 'method', 'selected_count', 'storage_bytes', 'actual_storage_bytes',
                  'complete_plan_cost', 'weighted_total_seconds', 'speedup', 'validated_queries', 'configuration_id']
        writer = csv.DictWriter(stream, fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
