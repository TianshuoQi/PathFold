"""Revise storage prices without changing frozen production query costs or timings.

All methods are solved again against one uniform conservative storage price.
Completed measurements are reused only with their original database, experiment
and exact checkpoint keys. Missing or mismatched old evidence never launches a
replacement query in the old campaign.
"""
import argparse
import copy
from fractions import Fraction
from pathlib import Path

from . import hetionet_implicit_campaign as campaign
from .hetionet_cost_choice_experiment import (Experiment, read, runtime_cost_audit,
                                             reuse_materialization)
from .hetionet_rewrite_rerun import compare_signatures
from .indexed import measured
from .select import digest, save
from myscripts.index_runtime_batches import (fingerprint, INDEX_REWRITE_POLICY,
                                            IMPLICIT_INDEX_REWRITE_POLICY)
from myscripts.measure_index_runtime import EngineGuard, StorageBudgetExceeded


RESERVE_BYTES = 16384
VERSION = 'hetionet-storage-only-revision-v1'


def remember(path, hashes):
    path = Path(path).resolve()
    value = campaign.file_hash(path)
    if str(path) in hashes and hashes[str(path)] != value:
        raise ValueError('Evidence changed while reading: ' + str(path))
    hashes[str(path)] = value
    return read(path)


def check_hashes(hashes):
    for path, expected in hashes.items():
        if campaign.file_hash(path) != expected:
            raise ValueError('Frozen revision evidence changed: ' + path)


def validate_storage(row, commands):
    allowance = 4096 * max(1, sum(not c.lstrip().upper().startswith('FILL ') for c in commands))
    growth = row.get('file_growth_bytes', {})
    if (row.get('unit') != 'bytes' or row.get('metadata_allowance_bytes') != allowance
            or any(type(v) is not int or v < 0 for v in growth.values())
            or row.get('allocated_file_growth_bytes') != sum(growth.values())
            or type(row.get('value')) is not int
            or row['value'] != sum(growth.values()) + allowance):
        raise ValueError('Incomplete or inconsistent per-index allocated storage evidence')


def collect_storage(previous, builds):
    """Accept completed definitions, including the one crossing the budget.

    Reused deployments retain the complete provenance chain back to native
    command inputs and successful statuses. A partial definition is never a
    source of a price, even when its physical files already exist.
    """
    hashes, memo, active, checked_engines = {}, {}, set(), set()

    def inspect(folder):
        folder = Path(folder).resolve()
        if folder in memo:
            return memo[folder]
        if folder in active:
            raise ValueError('Cyclic materialization provenance')
        active.add(folder)
        identity = remember(folder / 'selected.json', hashes)
        selected = identity['selected']
        cfg = remember(folder.parent.parent / 'experiment.json', hashes)
        engine_snapshot_path = folder.parent.parent / 'engine/snapshot.json'
        if engine_snapshot_path not in checked_engines:
            engine_snapshot = remember(engine_snapshot_path, hashes)
            if cfg['runner'] not in engine_snapshot['files_sha256']:
                raise ValueError('Historical builder executable is absent from its frozen engine')
            for path, expected in engine_snapshot['files_sha256'].items():
                if campaign.file_hash(path) != expected:
                    raise ValueError('Historical frozen builder changed: ' + path)
                hashes[str(Path(path).resolve())] = expected
            checked_engines.add(engine_snapshot_path)
        if (selected != sorted(set(selected)) or not set(selected) <= set(builds)
                or identity.get('engine_digest') != cfg.get('engine_digest')
                or identity.get('builds_sha256') != digest({cid: builds[cid] for cid in selected})):
            raise ValueError('Materialization identity or engine mismatch: ' + str(folder))
        complete = remember(folder / 'build-complete.json', hashes) if (folder / 'build-complete.json').is_file() else None
        if (folder / 'reuse.json').is_file():
            reuse = remember(folder / 'reuse.json', hashes)
            if (not complete or reuse.get('selected') != selected
                    or reuse.get('measurement_engine_digest') != cfg['engine_digest']
                    or reuse.get('builds_sha256') != identity['builds_sha256']):
                raise ValueError('Incomplete reused materialization provenance')
            for path, expected in reuse['source_json_sha256'].items():
                remember(path, hashes)
                if hashes[str(Path(path).resolve())] != expected:
                    raise ValueError('Reused materialization source changed: ' + path)
            source = Path(reuse['source_configuration']).resolve()
            parent, original_engine = inspect(source)
            source_engine = read(source.parent.parent / 'experiment.json')['engine_digest']
            # Older nested reuse records copied the direct parent's engine into
            # this field. The complete hash-checked chain, ending in successful
            # native commands, establishes the actual builder unambiguously.
            if (reuse['source_materialization_engine_digest'] not in (original_engine, source_engine)
                    or reuse['source_measurement_engine_digest'] != source_engine
                    or complete['storage'] != parent or set(parent) != set(selected)):
                raise ValueError('Reused storage differs from completed original definitions')
            storage = complete['storage']
        else:
            statuses = remember(folder / 'native-build-status.json', hashes)
            storage = remember(folder / 'native-storage-progress.json', hashes)
            if not set(storage) <= set(selected):
                raise ValueError('Unselected materialization storage')
            for cid, row in storage.items():
                commands = builds[cid]['commands']
                status = statuses[cid]
                if (status.get('complete') is not True or status.get('process_status') != 0
                        or status.get('commands_sha256') != fingerprint(commands)):
                    raise ValueError('Incomplete native definition cannot supply storage: ' + cid)
                job = remember(folder / ('native-build-' + cid + '-input.json'), hashes)
                output = remember(folder / ('native-build-' + cid + '-output.json'), hashes)
                if (job.get('commands') != commands or job.get('queries') != []
                        or Path(job['database']).resolve() != folder / 'database'
                        or output.get('complete') is not True):
                    raise ValueError('Native command evidence does not match index: ' + cid)
                validate_storage(row, commands)
            original_engine = cfg['engine_digest']
        if complete and (complete['selected'] != selected or complete['storage'] != storage
                         or set(storage) != set(selected)
                         or complete['storage_bytes'] != sum(r['value'] for r in storage.values())):
            raise ValueError('Completed deployment storage accounting is inconsistent')
        active.remove(folder)
        memo[folder] = storage, original_engine
        return memo[folder]

    observations = {}
    for folder in sorted((Path(previous) / 'configurations').iterdir()):
        if not folder.is_dir():
            continue
        storage, engine = inspect(folder)
        for cid, row in storage.items():
            reuse = read(folder / 'reuse.json') if (folder / 'reuse.json').is_file() else {}
            observations.setdefault(cid, []).append({'value': row['value'],
                'configuration_path': str(folder.resolve()), 'materialization_engine_digest': engine,
                'recorded_source_materialization_engine_digest': reuse.get('source_materialization_engine_digest'),
                'nested_original_builder_resolved_from_complete_chain': bool(reuse) and
                    reuse.get('source_materialization_engine_digest') != engine})
    check_hashes(hashes)
    return observations, hashes


def revise_storage(problem, observations, reserve=RESERVE_BYTES):
    """Apply one reserve to observed bytes; never compound existing reserves."""
    if type(reserve) is not int or reserve < 0:
        raise ValueError('Storage reserve must be a nonnegative integer')
    updated = copy.deepcopy(problem)
    known = {c['id'] for c in updated['candidates']}
    if not set(observations) <= known:
        raise ValueError('Storage observation refers to an unknown candidate')
    changes = []
    for candidate in updated['candidates']:
        old = Fraction(str(candidate['size_bytes']))
        values = [r['value'] for r in observations.get(candidate['id'], [])]
        if any(type(v) is not int or v <= 0 for v in values):
            raise ValueError('Storage observations must be positive complete integer byte counts')
        new = max(old, max(values) + reserve) if values else old
        if new != old:
            candidate['size_bytes'] = int(new) if new.denominator == 1 else str(new)
            changes.append({'candidate_id': candidate['id'], 'old_bytes': str(old),
                'new_bytes': str(new), 'maximum_observed_bytes': max(values)})
    if updated['queries'] != problem['queries']:
        raise AssertionError('Storage revision changed query costs')
    return updated, changes


def load_verified_measurement(cfg, folder, workload, guard, targets, baseline=None):
    """Read and revalidate all original checkpoints without opening a database."""
    folder = Path(folder).resolve()
    hashes = {}
    saved = remember(folder / 'validated.json', hashes)
    database = Path(saved['database']).resolve()
    snapshot = remember(folder / 'database-snapshot.json', hashes)
    campaign.require_snapshot(database, snapshot)
    implicit = baseline is not None
    context = digest({'experiment': cfg, 'selected_targets': targets,
        'database_snapshot': snapshot, 'baseline_signatures': None if baseline is None else
            {q: v['signature'] for q, v in baseline['queries'].items()}})
    observations = {}
    for query in workload:
        qid = query['id']
        text = {'id': qid, 'cypher': query['cypher'], 'ordered': False, 'capture_logical_plan': True}
        job = {'database': str(database), 'queries': [text], 'commands': [],
            'runs': cfg['runs'], 'warmup': cfg['warmup'], 'max_rows': 100000,
            'index_rewrite_policy': IMPLICIT_INDEX_REWRITE_POLICY if implicit else INDEX_REWRITE_POLICY}
        expected = fingerprint([job, cfg['query_timeout_seconds'], context, guard.digest])
        checkpoint = remember(folder / (qid + '-checkpoint.json'), hashes)
        recorded_job = remember(folder / (qid + '-input.json'), hashes)
        output = remember(folder / (qid + '-output.json'), hashes)
        if checkpoint.get('key') != expected or recorded_job != job or output != checkpoint.get('result'):
            raise ValueError('Measurement cache identity differs; refusing old evidence: ' + qid)
        raw = checkpoint['result']
        observation = measured(raw, cfg['runs'], cfg['warmup'])
        plan = campaign.verify_plan(raw['queries'][0], targets, implicit)
        if baseline is not None and list(observation['signature']) != list(baseline['queries'][qid]['signature']):
            raise ValueError('Cached typed result differs from the baseline: ' + qid)
        observations[qid] = {**observation, **plan, 'count': query['count'],
            'model_query_id': query['model_query_id'], 'result_matches_baseline': implicit,
            'samples': raw['queries'][0]['samples']}
    rebuilt = {'status': 'passed', 'queries': observations, 'failures': [],
        'database': str(database), 'implicit_rewrite': implicit, 'validated_queries': len(observations),
        'queries_with_selected_target_in_plan': sum(bool(q['plan_mentions_selected_candidates']) for q in observations.values()),
        'used_candidates_in_plans': sorted({cid for q in observations.values() for cid in q['plan_mentions_selected_candidates']}),
        'weighted_total_ms': sum(q['count'] * q['median_ms'] for q in observations.values())}
    # Signatures returned by measured are tuples; persisted JSON stores lists.
    if digest(rebuilt) != digest(saved):
        raise ValueError('Cached validated summary differs from independently rebuilt observations')
    guard.verify(full=True)
    check_hashes(hashes)
    return saved, {'cache_context': context, 'files_sha256': hashes,
        'measurement_directory': str(folder),
        'baseline_signatures': None if baseline is None else {q: v['signature'] for q, v in baseline['queries'].items()},
        'verified_queries': len(observations), 'database': str(database),
        'validation': 'original_checkpoint_key_and_job_and_output_and_typed_samples_recomputed_without_execution'}


class StorageRevision(Experiment):
    def __init__(self, args):
        super().__init__(args)
        self.previous = args.previous.resolve()
        if self.previous == self.root or self.previous in self.root.parents or self.root in self.previous.parents:
            raise ValueError('Revision root must be separate from the prior frozen campaign')
        old_manifest = read(self.previous / 'manifest.json')
        old_cfg = read(self.previous / 'experiment.json')
        if (old_manifest['probe'] != str(self.probe) or old_manifest['engine_digest'] != self.guard.digest
                or old_cfg['runner'] != str(args.runner.resolve())
                or read(old_manifest['statistics_path']) != read(self.statistics)):
            raise ValueError('A storage-only revision requires the exact previous engine paths and statistics')

    def prepare(self):
        final_path = self.previous / 'final-selection.json'
        final = read(final_path)
        old = read(final['problem'])
        if final.get('status') != 'passed' or digest(old) != final['problem_sha256']:
            raise ValueError('Previous final model is not certified')
        observations, hashes = collect_storage(self.previous, self.builds)
        for path in [final_path, Path(final['problem']), self.previous / 'manifest.json',
                     self.previous / 'experiment.json', self.previous / 'engine/snapshot.json']:
            remember(path, hashes)
        source = Path(__file__).resolve()
        archive = self.root / 'validation/source-archive/selection' / source.name
        archive.parent.mkdir(parents=True, exist_ok=True)
        source_bytes = source.read_bytes()
        if archive.exists() and archive.read_bytes() != source_bytes:
            raise ValueError('Archived revision implementation changed')
        if not archive.exists():
            archive.write_bytes(source_bytes)
        hashes[str(source)] = hashes[str(archive)] = campaign.file_hash(source)
        snapshot = read(self.previous / 'engine/snapshot.json')
        for path, expected in snapshot['files_sha256'].items():
            # Executables are binary; only hash them.
            if campaign.file_hash(path) != expected:
                raise ValueError('Frozen engine changed: ' + path)
            hashes[str(Path(path).resolve())] = expected
        problem, changes = revise_storage(old, observations)
        old_prices = {c['id']: c['size_bytes'] for c in old['candidates']}
        candidate_prices = {c['id']: {'previous_size_bytes': old_prices[c['id']],
            'maximum_observed_completed_bytes': max((r['value'] for r in observations.get(c['id'], [])), default=None),
            'reserve_bytes': RESERVE_BYTES, 'revised_size_bytes': c['size_bytes']}
            for c in problem['candidates']}
        evidence = {'version': VERSION, 'status': 'passed', 'previous_root': str(self.previous),
            'source_problem': final['problem'], 'source_problem_sha256': digest(old),
            'revised_problem_sha256': digest(problem), 'queries_sha256': digest(old['queries']),
            'queries_and_plan_costs_unchanged': problem['queries'] == old['queries'],
            'policy': 'max(previous_price, maximum_complete_observed_bytes + reserve_bytes)',
            'reserve_bytes': RESERVE_BYTES, 'reserve_compounded': False,
            'latencies_used_for_selection': False, 'observations': observations, 'changes': changes,
            'candidate_prices': candidate_prices,
            'revision_source_archive': str(archive),
            'files_sha256': hashes}
        campaign.immutable(self.root / 'storage-revision.json', evidence)
        campaign.immutable(self.root / 'estimated/problem.json', problem)
        campaign.immutable(self.root / 'workload.json', self.workload)
        campaign.immutable(self.root / 'reprice-complete.json', {'status': 'passed',
            'kind': 'storage_only_inherited_frozen_production_costs',
            'problem_sha256': digest(problem), 'original_plan_count': sum(len(q['plans']) for q in old['queries']),
            'costs_repriced': False, 'executes_queries': False, 'executes_fills': False,
            'evidence': str(self.root / 'storage-revision.json')})
        self.verify_inputs()
        campaign.event('storage_revision_prepared', changed_candidates=len(changes),
                       observed_candidates=len(observations), query_costs_unchanged=True)

    def verify_inputs(self):
        super().verify_inputs()
        path = self.root / 'storage-revision.json'
        if path.exists():
            check_hashes(read(path)['files_sha256'])

    def measure(self):
        final = read(self.root / 'final-selection.json')
        if final.get('status') != 'passed' or final.get('all_selected_query_scores_equal_model_costs') is not True:
            raise ValueError('Stable production/model closure is required')
        runner = self.args.runner.resolve()
        guard = EngineGuard(runner)
        old_cfg = read(self.previous / 'experiment.json')
        if guard.digest != old_cfg['engine_digest'] or self.library / 'libneug.so' not in guard.paths:
            raise ValueError('Previous measurements use another engine')
        cfg = {**old_cfg, 'source_final_selection': final, 'timing_samples_reused': True,
            'engine_library_directory': str(self.library),
            'timing': 'sum_original_query_frequency_times_verified_median_latency',
            'measurement_policy': 'unchanged_catalogs_reuse_original_verified_samples_changed_catalogs_execute_fresh',
            'storage_revision': str(self.root / 'storage-revision.json')}
        campaign.immutable(self.root / 'experiment.json', cfg)
        oracle = read(self.source / 'baseline/validated.json')
        baseline, base_evidence = load_verified_measurement(old_cfg, self.previous / 'baseline',
            self.workload, guard, {})
        compare_signatures(baseline, oracle)
        base_link = self.root / 'baseline'
        if base_link.exists() or base_link.is_symlink():
            if base_link.resolve() != (self.previous / 'baseline').resolve():
                raise ValueError('Revision baseline belongs to another experiment')
        else:
            base_link.symlink_to(self.previous / 'baseline', target_is_directory=True)
        prior = read(self.previous / 'results.json')
        if prior['configuration'] != old_cfg:
            raise ValueError('Previous result configuration differs from experiment')
        prior_sets = {tuple(sorted(r['selected'])): r for r in prior['results'] if r['status'] == 'passed'}
        provenance = {'no-index': {'timing_samples_reused': True, 'source_measurement_campaign': str(self.previous),
            'configuration_path': str((self.previous / 'baseline').resolve()),
            'source_experiment_path': str(self.previous / 'experiment.json'),
            'source_experiment_sha256': campaign.file_hash(self.previous / 'experiment.json'),
            'engine_digest': guard.digest, 'selected': [], **base_evidence}}
        rows, completed = [], {}
        problem = read(final['problem'])
        cost_audits = {'no-index': runtime_cost_audit(problem, [], baseline)}
        selected_root = Path(final['selections'])
        for summary in read(selected_root / 'selection-summary.json'):
            budget, method = summary['budget_bytes'], summary['method']
            selected = sorted(read(selected_root / str(budget) / method / 'deployment-selection.json')['selected'])
            cid = digest(selected)[:20] if selected else 'no-index'
            if selected and cid not in completed:
                prior_row = prior_sets.get(tuple(selected))
                if prior_row:
                    folder = Path(prior_row['configuration_path']).resolve()
                    identity, deployment = read(folder / 'selected.json'), read(folder / 'build-complete.json')
                    if (identity != {'selected': selected, 'engine_digest': guard.digest,
                                     'builds_sha256': digest({c: self.builds[c] for c in selected})}
                            or deployment['selected'] != selected
                            or deployment['storage_bytes'] != sum(v['value'] for v in deployment['storage'].values())
                            or deployment['storage_bytes'] != prior_row['actual_storage_bytes']):
                        raise ValueError('Prior deployment identity or storage mismatch')
                    campaign.require_snapshot(folder / 'database', deployment['database_snapshot'])
                    result, reuse_evidence = load_verified_measurement(old_cfg, folder / 'measurements',
                        self.workload, guard, campaign.targets(self.builds, selected), baseline)
                    for path in (folder / 'selected.json', folder / 'build-complete.json', self.previous / 'results.json'):
                        reuse_evidence['files_sha256'][str(path)] = campaign.file_hash(path)
                    reused, origin = True, self.previous
                else:
                    folder = self.root / 'configurations' / cid
                    try:
                        reusable = reuse_materialization(self.source, selected, folder, budget, self.builds, guard.digest,
                            prior_roots=self.args.reuse_materializations)
                        database, deployment = reusable or campaign.deploy(cfg, Path(baseline['database']),
                            self.builds, selected, folder, budget, guard)
                    except StorageBudgetExceeded:
                        raise ValueError('Revised selection still exceeds actual Budget; preserve evidence without pruning')
                    result = campaign.measure(cfg, database, folder / 'measurements', self.workload, guard,
                        campaign.targets(self.builds, selected), baseline=baseline)
                    result, reuse_evidence = load_verified_measurement(cfg, folder / 'measurements',
                        self.workload, guard, campaign.targets(self.builds, selected), baseline)
                    reused, origin = False, self.root
                compare_signatures(result, oracle)
                if deployment['storage_bytes'] > budget:
                    raise ValueError('Selected deployment exceeds this Budget')
                completed[cid] = result, deployment, folder
                cost_audits[cid] = runtime_cost_audit(problem, selected, result)
                provenance[cid] = {'timing_samples_reused': reused, 'source_measurement_campaign': str(origin),
                    'configuration_path': str(folder), 'source_experiment_path': str(origin / 'experiment.json'),
                    'source_experiment_sha256': campaign.file_hash(origin / 'experiment.json'),
                    'engine_digest': guard.digest, 'selected': selected,
                    'builds_sha256': digest({c: self.builds[c] for c in selected}), **reuse_evidence}
            result, deployment, folder = completed[cid] if selected else (
                baseline, {'storage_bytes': 0, 'build_wall_seconds': 0}, self.previous / 'baseline')
            if deployment['storage_bytes'] > budget:
                raise ValueError('Shared selected deployment exceeds this Budget')
            rows.append({'budget_bytes': budget, 'method': method, 'status': 'passed',
                'selected_count': len(selected), 'selected': selected, 'configuration_id': cid,
                'configuration_path': str(folder), 'estimated_storage_bytes': float(Fraction(str(summary['storage_bytes']))),
                'actual_storage_bytes': deployment['storage_bytes'],
                'materialization_reused': provenance[cid]['timing_samples_reused'] or deployment.get('materialization_reused', False),
                'timing_samples_reused': provenance[cid]['timing_samples_reused'],
                'source_measurement_campaign': provenance[cid]['source_measurement_campaign'],
                'measurement_provenance': str(self.root / 'measurement-reuse.json'),
                'weighted_total_seconds': result['weighted_total_ms'] / 1000,
                'weighted_average_ms': result['weighted_total_ms'] / 100000,
                'speedup': baseline['weighted_total_ms'] / result['weighted_total_ms'],
                'queries_with_selected_target_in_plan': result['queries_with_selected_target_in_plan'],
                'validated_queries': result['validated_queries'],
                'model_gain_ratio_to_opt': summary['gain_ratio_to_complete_plan_optimum'],
                'model_complete_plan_cost': summary['complete_plan_cost'],
                'selection_wall_seconds': summary['selection_wall_seconds'],
                'build_wall_seconds': 0 if provenance[cid]['timing_samples_reused'] else deployment['build_wall_seconds']})
            campaign.report(self.root, cfg, rows, baseline)
            save(self.root / 'measurement-reuse.json', {'status': 'passed', 'configurations': provenance,
                'old_campaign_files_modified': False, 'cache_misses_may_execute_in_old_directories': False})
            save(self.root / 'runtime-model-cost-audit.json', {'configurations': cost_audits,
                'runtime_costs_used_to_reselect': False,
                'all_opened_database_scores_equal_metadata_model': all(a['all_costs_equal'] for a in cost_audits.values())})
        guard.verify(full=True)
        self.verify_inputs()
        for entry in provenance.values():
            check_hashes(entry.get('files_sha256', {}))
        all_results = {'no-index': baseline, **{cid: value[0] for cid, value in completed.items()}}
        counts = {cid: sum(len(q['samples']) for q in result['queries'].values()) for cid, result in all_results.items()}
        evidence = [self.root / name for name in ('results.json', 'runtime-model-cost-audit.json',
            'final-selection.json', 'measurement-reuse.json', 'storage-revision.json')]
        evidence.append(self.previous / 'baseline/validated.json')
        evidence += [folder / name for _, _, folder in completed.values()
                     for name in ('build-complete.json', 'measurements/validated.json')]
        save(self.root / 'measurement-complete.json', {'status': 'passed',
            'method_budget_cases': len(rows), 'validated_query_case_count': sum(r['validated_queries'] for r in rows),
            'unique_configurations_including_baseline': len(all_results),
            'executed_samples': sum(n for cid, n in counts.items() if not provenance[cid]['timing_samples_reused']),
            'reused_samples': sum(n for cid, n in counts.items() if provenance[cid]['timing_samples_reused']),
            'total_validated_samples': sum(counts.values()),
            'all_result_signatures_match_frozen_baseline': True, 'all_actual_storage_within_budget': True,
            'all_metadata_production_scores_equal_selected_model': True,
            'all_opened_database_scores_equal_metadata_model': all(a['all_costs_equal'] for a in cost_audits.values()),
            'unknown_opened_database_score_count': sum(a['unknown_cost_count'] for a in cost_audits.values()),
            'files_sha256': {str(path.resolve()): campaign.file_hash(path) for path in evidence}})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('source', 'root', 'previous', 'probe', 'library', 'runner', 'base-statistics'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--reuse-materializations', type=Path, action='append', default=[])
    parser.add_argument('--stage', choices=['prepare', 'select', 'measure', 'all'], default='prepare')
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--timeout', type=int, default=180)
    parser.add_argument('--exact-timeout', type=int, default=3600)
    parser.add_argument('--max-rounds', type=int, default=10)
    args = parser.parse_args(argv)
    if min(args.workers, args.timeout, args.exact_timeout, args.max_rounds) <= 0:
        parser.error('Worker counts, timeouts and refinement rounds must be positive')
    experiment = StorageRevision(args)
    if args.stage in ('prepare', 'all'):
        experiment.prepare()
    if args.stage in ('select', 'all'):
        experiment.select()
    if args.stage in ('measure', 'all'):
        experiment.measure()


if __name__ == '__main__':
    main()
