"""Repeat Hetionet selection with observed space and a uniform metadata reserve.

This creates a separate round. It changes only candidate space estimates and
reuses successful same-campaign measurements under their original cache context.
The reserve is an estimate, and every deployment still has an actual-space guard.
"""
import argparse
import copy
import csv
from fractions import Fraction
import json
import math
from pathlib import Path

from . import hetionet_implicit_campaign as campaign
from .select import METHODS, digest, read, save, solve_budgets
from myscripts.index_runtime_batches import INDEX_REWRITE_POLICY, fingerprint
from myscripts.measure_index_runtime import EngineGuard, StorageBudgetExceeded


RESERVE_BYTES = 16_384
METADATA_FILES = ('catalog_indexes.shadow', 'catalog_indexes.shadow.building', 'graph.yaml', 'schema')
VERSION = 'hetionet-observed-space-and-persistent-metadata-reserve-v2'


def load(path):
    """Measured elapsed times must remain numbers, unlike exact model rationals."""
    return json.loads(Path(path).read_text())


def immutable(path, value):
    path = Path(path)
    if path.exists():
        if load(path) != value:
            raise ValueError('Budget round inputs changed: ' + str(path))
        return
    save(path, value)


def collect_storage_evidence(root, evidence_roots, builds, engine_digest):
    """Read completed-candidate allocation evidence, including stopped deployments.

    No query samples, query times or build elapsed times enter this pass. A
    candidate's storage record is usable only after its own complete native build.
    """
    observations, files, configurations = {}, {}, {}
    base = (root / 'prepare/base-db').resolve()

    def read_evidence(path):
        expected = campaign.file_hash(path)
        value = load(path)
        if campaign.file_hash(path) != expected:
            raise ValueError('Storage evidence changed while reading: ' + str(path))
        files[str(path)] = expected
        return value

    for evidence_root in evidence_roots:
        if not evidence_root.is_dir():
            raise ValueError('Storage evidence directory does not exist: ' + str(evidence_root))
        for progress in sorted(evidence_root.rglob('native-storage-progress.json')):
            progress = progress.resolve()
            if str(progress) in files:
                continue
            folder = progress.parent
            selected_path = folder / 'selected.json'
            selected_record = read_evidence(selected_path)
            selected = selected_record.get('selected', [])
            if (not selected or selected != sorted(set(selected)) or set(selected) - set(builds)
                    or selected_record != {'selected': selected, 'engine_digest': engine_digest,
                        'builds_sha256': digest({cid: builds[cid] for cid in selected})}):
                raise ValueError('Storage evidence has different definitions or engine: ' + str(selected_path))
            marker = read_evidence(folder / 'database/.index-runtime-sandbox')
            if Path(marker.get('source', '')).resolve() != base:
                raise ValueError('Storage evidence does not come from this campaign baseline: ' + str(folder))
            statuses = read_evidence(folder / 'native-build-status.json')
            storage = read_evidence(progress)
            if not isinstance(storage, dict) or not storage or set(storage) - set(selected):
                raise ValueError('Storage progress contains undeclared candidates: ' + str(progress))
            configurations.setdefault(digest(selected)[:20], []).append(str(folder))
            for cid, record in storage.items():
                status = statuses.get(cid, {})
                commands = builds[cid]['commands']
                if (status.get('complete') is not True or type(status.get('process_status')) is not int
                        or status['process_status'] != 0
                        or status.get('commands_sha256') != fingerprint(commands)):
                    raise ValueError('Storage candidate did not finish its native build: ' + cid)
                value = record.get('value')
                growth = record.get('allocated_file_growth_bytes')
                allowance = record.get('metadata_allowance_bytes')
                file_growth = record.get('file_growth_bytes')
                net = record.get('net_allocated_change_bytes')
                expected_allowance = 4096 * max(1, sum(
                    not command.lstrip().upper().startswith('FILL ') for command in commands))
                if (record.get('unit') != 'bytes' or type(value) is not int or value <= 0
                        or type(growth) is not int or growth < 0 or growth % 512
                        or type(allowance) is not int or allowance != expected_allowance
                        or value != growth + allowance or not isinstance(file_growth, dict)
                        or any(not isinstance(name, str) or Path(name).is_absolute()
                               or '..' in Path(name).parts or type(size) is not int or size <= 0 or size % 512
                               for name, size in file_growth.items())
                        or sum(file_growth.values()) != growth or type(net) is not int
                        or net > growth or net % 512):
                    raise ValueError('Invalid candidate allocation/metadata decomposition: ' + cid + ' in ' + str(progress))
                found = observations.setdefault(cid, {'max_observed_bytes': 0, 'sources': []})
                found['max_observed_bytes'] = max(found['max_observed_bytes'], value)
                found['sources'].append({'storage_file': str(progress), 'storage_file_sha256': files[str(progress)],
                    'configuration_path': str(folder), 'observed_bytes': value,
                    'allocated_file_growth_bytes': growth, 'metadata_allowance_bytes': allowance,
                    'candidate_build_complete': True})
    for path, expected in files.items():
        if campaign.file_hash(path) != expected:
            raise ValueError('Storage evidence changed during collection: ' + path)
    return {'roots': [str(path) for path in evidence_roots], 'input_sha256': files,
            'observations': observations, 'configurations_by_id': configurations,
            'candidate_count_with_observations': len(observations),
            'storage_progress_file_count': sum(Path(path).name == 'native-storage-progress.json' for path in files),
            'query_timings_read_for_storage_prices': False}


def adjusted_problem(original, observations=None):
    """Keep every query, frequency, candidate identity and query cost unchanged."""
    result = copy.deepcopy(original)
    if len(result['candidates']) != 258:
        raise ValueError('Expected the frozen 258-candidate Hetionet pool')
    observations = observations or {}
    if set(observations) - {candidate['id'] for candidate in result['candidates']}:
        raise ValueError('Observed storage contains candidates outside the frozen pool')
    changes = []
    for candidate in result['candidates']:
        previous = Fraction(str(candidate['size_bytes']))
        if previous < 0 or previous.denominator != 1:
            raise ValueError('Candidate space estimate must be a nonnegative integer')
        observed = observations.get(candidate['id'])
        maximum = observed['max_observed_bytes'] if observed else None
        if maximum is not None and (type(maximum) is not int or maximum <= 0):
            raise ValueError('Observed storage maximum must be a positive integer')
        candidate['size_bytes'] = max(int(previous), maximum or 0) + RESERVE_BYTES
        changes.append({'id': candidate['id'], 'original_estimated_bytes': int(previous),
                        'observed_max_bytes': maximum, 'observed_sources': observed['sources'] if observed else [],
                        'reserve_bytes': RESERVE_BYTES, 'estimated_bytes': candidate['size_bytes']})
    policy = {'version': VERSION, 'candidate_count': len(changes),
        'additional_bytes_per_candidate': RESERVE_BYTES, 'bytes_per_metadata_file': 4096,
        'persistent_metadata_files': list(METADATA_FILES), 'is_proven_bound': False,
        'policy': 'max(original estimated bytes, maximum observed completed-candidate bytes) + uniform reserve',
        'candidate_count_with_observations': len(observations),
        'query_costs_changed': False, 'frequencies_changed': False, 'candidate_pool_changed': False,
        'runtime_latency_used_for_selection': False,
        'measured_storage_used_for_selection': bool(observations),
        'reason': 'Correct observed cardinality/allocation underestimates, then reserve one block for each persistent metadata file',
        'actual_deployment_storage_check': 'required after each completed native definition'}
    result.setdefault('model_provenance', {})['persistent_metadata_reserve_round'] = policy
    if result['queries'] != original['queries']:
        raise AssertionError('A storage-only round changed workload costs')
    return result, {'policy': policy, 'candidates': changes}


def validate_baseline(root, cfg, queries, guard):
    """Recheck archived samples and their exact cache inputs without running a query."""
    base, folder = root / 'prepare/base-db', root / 'baseline'
    expected_snapshot = load(root / 'prepare/base-db-snapshot.json')
    campaign.require_snapshot(base, expected_snapshot)
    if load(folder / 'database-snapshot.json') != expected_snapshot:
        raise ValueError('Baseline measurements refer to a different database snapshot')
    baseline = load(folder / 'validated.json')
    if (baseline.get('status') != 'passed' or baseline.get('failures')
            or baseline.get('implicit_rewrite') is not False
            or baseline.get('database') != str(base) or baseline.get('validated_queries') != len(queries)
            or set(baseline.get('queries', {})) != {query['id'] for query in queries}):
        raise ValueError('Original baseline is incomplete or has the wrong context')
    context = digest({'experiment': cfg, 'selected_targets': {},
                      'database_snapshot': expected_snapshot, 'baseline_signatures': None})
    total, evidence = 0.0, {}
    for query in queries:
        qid = query['id']
        ip, op, cp = (folder / (qid + suffix) for suffix in
                      ('-input.json', '-output.json', '-checkpoint.json'))
        request = {'database': str(base), 'queries': [{'id': qid, 'cypher': query['cypher'],
            'ordered': False, 'capture_logical_plan': True}], 'commands': [],
            'runs': cfg['runs'], 'warmup': cfg['warmup'], 'max_rows': 100000,
            'index_rewrite_policy': INDEX_REWRITE_POLICY}
        raw, cached = load(op), load(cp)
        expected_key = fingerprint([request, cfg['query_timeout_seconds'], context, guard.digest])
        if load(ip) != request or cached.get('key') != expected_key or cached.get('result') != raw:
            raise ValueError('Original baseline cache identity differs: ' + qid)
        observed = campaign.measured(raw, cfg['runs'], cfg['warmup'])
        plan = campaign.verify_plan(raw['queries'][0], {}, False)
        saved = baseline['queries'][qid]
        if any(saved.get(key) != value for key, value in {**observed, **plan,
                'count': query['count'], 'model_query_id': query['model_query_id'],
                'samples': raw['queries'][0]['samples']}.items()):
            raise ValueError('Baseline summary differs from its stable typed samples: ' + qid)
        elapsed = observed['median_ms']
        if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)) or not math.isfinite(elapsed) or elapsed <= 0:
            raise ValueError('Invalid baseline median latency: ' + qid)
        total += query['count'] * elapsed
        evidence[qid] = {'signature': observed['signature'], 'median_ms': elapsed,
            'sample_count': len(saved['samples']),
            'files_sha256': {str(path): campaign.file_hash(path) for path in (ip, op, cp)}}
    if not math.isclose(total, baseline['weighted_total_ms'], rel_tol=1e-12, abs_tol=1e-8):
        raise ValueError('Baseline weighted total differs from its original samples')
    guard.verify()
    return baseline, {'status': 'passed', 'queries': evidence, 'opens_database': False,
                      'reruns_baseline': False, 'weighted_total_ms': total}


def check_original_session(root, cfg):
    session = load(root / 'measurement-session.json')
    if session.get('experiment') != cfg:
        raise ValueError('Original measurement session and experiment differ')
    hashes = session.get('files_sha256', {})
    required = {'selection/hetionet_implicit_campaign.py', 'myscripts/index_runtime_batches.py',
                'myscripts/measure_index_runtime.py', 'selection/indexed.py'}
    if not required.issubset(hashes):
        raise ValueError('Original measurement session lacks implementation hashes')
    for relative, expected in hashes.items():
        path = campaign.ROOT / relative
        if not path.is_file() or campaign.file_hash(path) != expected:
            raise ValueError('Original measurement input/implementation changed: ' + str(path))


def reusable_deployment(folder, selected, builds, budget, guard):
    """Return a fully verified existing deployment, or a recorded reuse rejection."""
    complete, database = folder / 'build-complete.json', folder / 'database'
    if not complete.is_file() or not database.is_dir():
        return None, 'missing_completed_deployment'
    record = load(complete)
    expected = {'selected': sorted(selected), 'engine_digest': guard.digest,
                'builds_sha256': digest({cid: builds[cid] for cid in selected})}
    if not (folder / 'selected.json').is_file() or load(folder / 'selected.json') != expected:
        return None, 'selected_definition_or_engine_mismatch'
    if record.get('selected') != sorted(selected):
        return None, 'completed_selection_mismatch'
    if record.get('storage_bytes', math.inf) > budget:
        return None, 'completed_deployment_exceeds_current_budget'
    if set(record.get('storage', {})) != set(selected) or sum(
            item['value'] for item in record['storage'].values()) != record['storage_bytes']:
        return None, 'incomplete_storage_evidence'
    try:
        campaign.require_snapshot(database, record['database_snapshot'])
    except (ValueError, KeyError):
        return None, 'deployment_snapshot_mismatch'
    return (database, record), None


def round_folder(output, cid, budget, selected, builds, guard):
    """Preserve interrupted and failed builds; never resume a partial FILL."""
    rejected = []
    for attempt in range(1000):
        name = cid if attempt == 0 else cid + '-budget-' + str(budget) + (
            '' if attempt == 1 else '-attempt-' + str(attempt))
        folder = output / 'configurations' / name
        if not folder.exists():
            return folder, None, rejected
        existing, reason = reusable_deployment(folder, selected, builds, budget, guard)
        if existing is not None:
            return folder, None, rejected
        stop = folder / 'budget-stop.json'
        if stop.is_file() and load(stop).get('budget_bytes') == budget:
            return folder, load(stop), rejected
        rejected.append({'folder': str(folder), 'reason': reason})
    raise ValueError('Too many incomplete attempts for one configuration')


def publish(output, cfg, rows, baseline, provenance):
    campaign.report(output, cfg, rows, baseline)
    results = load(output / 'results.json')
    results['budget_round'] = provenance
    save(output / 'results.json', results)
    csv_path = output / 'results.csv'
    with csv_path.open() as stream:
        columns = next(csv.reader(stream))
    columns += ['configuration_path', 'reused_original_configuration', 'reused_evidence_configuration', 'evidence']
    with csv_path.open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    report = output / 'report.md'
    with report.open('a') as stream:
        stream.write('\nThis round takes, for each candidate, the larger of the original space estimate and the largest observed space of a complete build of that candidate in the same round, '
            'and adds 16,384 bytes to all of them: '
            'a 4 KiB reservation for each of the four persistent metadata files. The 258 candidates, query costs and frequencies are unchanged; '
            'this reservation is not a proven upper bound; each deployment still checks the actual space, and configurations over the limit keep their failed status.\n\n'
            'Identical completed evidence-directory configurations share measured samples after the engine, definitions, database snapshot and current budget are checked; '
            'configuration_path records the actual evidence directory. Old failed directories are kept; their completed candidates provide only space evidence, '
            'and the query times of failed configurations are not reused.\n\n'
            'See [space price sources](provenance.json), [per-candidate estimates and observations](storage-adjustments.json), '
            '[space input evidence](storage-evidence.json) and [baseline sample review](baseline-validation.json).\n')


def run(root, output, storage_evidence=None):
    root, output = Path(root).resolve(), Path(output).resolve()
    if root == output or output in root.parents:
        raise ValueError('Budget round must use a separate output directory')
    evidence_roots = sorted({Path(path).resolve() for path in
                             (storage_evidence if storage_evidence is not None else [root / 'configurations'])})
    if not evidence_roots or any(path == output or path in output.parents or output in path.parents
                                 for path in evidence_roots):
        raise ValueError('Storage evidence roots must be nonempty and disjoint from this round output')
    cfg = load(root / 'experiment.json')
    if cfg.get('budgets_bytes') != campaign.BUDGETS or set(cfg.get('methods', [])) != set(METHODS):
        raise ValueError('Expected the agreed five budgets and four selection methods')
    check_original_session(root, cfg)
    guard = EngineGuard(Path(cfg['runner']))
    if guard.digest != cfg['engine_digest']:
        raise ValueError('Benchmark engine changed since original measurements')
    source = Path(cfg['database'])
    if source == output or source in output.parents or output in source.parents:
        raise ValueError('Output and source database must be disjoint')
    campaign.require_snapshot(source, cfg['database_snapshot'])
    if campaign.file_hash(cfg['history']) != cfg['history_sha256']:
        raise ValueError('Original workload history changed')
    queries = campaign.workload(Path(cfg['history']))
    if load(root / 'workload.json') != queries:
        raise ValueError('Original workload manifest changed')
    campaign.event('reserve_round_baseline_validation_started')
    baseline, baseline_validation = validate_baseline(root, cfg, queries, guard)
    original = read(root / 'estimated/problem.json')
    builds = read(root / 'plans/native-builds.json')
    campaign.event('reserve_round_storage_evidence_started', roots=[str(path) for path in evidence_roots])
    storage_inputs = collect_storage_evidence(root, evidence_roots, builds, guard.digest)
    problem, adjustment = adjusted_problem(original, storage_inputs['observations'])
    campaign.event('reserve_round_storage_evidence_completed',
        observed_candidates=storage_inputs['candidate_count_with_observations'],
        storage_files=storage_inputs['storage_progress_file_count'])
    frequencies = {query['id']: Fraction(str(query['frequency'])) for query in problem['queries']}
    if frequencies != {query['model_query_id']: Fraction(query['count'], 100000) for query in queries}:
        raise ValueError('Selection frequencies differ from the measured workload')
    input_paths = [root / relative for relative in ('experiment.json', 'measurement-session.json',
        'workload.json', 'estimated/problem.json', 'plans/native-builds.json', 'enumeration/result.json',
        'prepare/base-db-snapshot.json', 'baseline/database-snapshot.json', 'baseline/validated.json')]
    implementation_paths = [Path(__file__).resolve()] + [campaign.ROOT / relative for relative in (
        'selection/select.py', 'selection/exact.py', 'selection/optimizer.py',
        'selection/ranked_baselines.py', 'selection/hetionet_implicit_campaign.py',
        'selection/indexed.py', 'myscripts/measure_index_runtime.py', 'myscripts/index_runtime_batches.py')]
    provenance = {'version': VERSION, 'source_campaign': str(root), 'output': str(output),
        'experiment': cfg, 'reserve': adjustment['policy'], 'baseline_rerun': False,
        'input_sha256': {str(path): campaign.file_hash(path) for path in input_paths},
        'storage_evidence_roots': storage_inputs['roots'],
        'storage_input_sha256': storage_inputs['input_sha256'],
        'storage_adjustments_sha256': digest(adjustment),
        'implementation_sha256': {str(path): campaign.file_hash(path) for path in implementation_paths},
        'baseline_validation_sha256': digest(baseline_validation),
        'query_costs_sha256': digest(original['queries']), 'problem_sha256': digest(problem)}
    if output.exists() and any(output.iterdir()) and not (output / 'provenance.json').is_file():
        raise ValueError('Unowned budget-round output directory is not empty')
    output.mkdir(parents=True, exist_ok=True)
    immutable(output / 'provenance.json', provenance)
    immutable(output / 'problem.json', problem)
    immutable(output / 'storage-adjustments.json', adjustment)
    immutable(output / 'storage-evidence.json', storage_inputs)
    immutable(output / 'baseline-validation.json', baseline_validation)
    immutable(output / 'workload.json', queries)
    link = output / 'baseline'
    if link.is_symlink():
        if link.resolve() != (root / 'baseline').resolve():
            raise ValueError('Budget round baseline link changed')
    elif link.exists():
        raise ValueError('Expected a shared original baseline evidence link')
    else:
        link.symlink_to(root / 'baseline', target_is_directory=True)
    campaign.event('reserve_round_baseline_validated', queries=len(queries), baseline_rerun=False)
    selection_checkpoint = output / 'selection-complete.json'
    if selection_checkpoint.is_file():
        for filename, expected in load(selection_checkpoint)['files_sha256'].items():
            if campaign.file_hash(filename) != expected:
                raise ValueError('Completed selection artifact changed: ' + filename)
        campaign.event('reserve_round_selection_reused')
    else:
        campaign.event('reserve_round_selection_started')
        solve_budgets(problem, campaign.BUDGETS, output / 'selections', methods=tuple(METHODS),
            enumeration=read(root / 'enumeration/result.json'), workers=1, time_limit=3600)
        immutable(selection_checkpoint, {'files_sha256': {
            str(path): campaign.file_hash(path) for path in sorted((output / 'selections').rglob('*.json'))}})
        campaign.event('reserve_round_selection_completed')
    summaries = read(output / 'selections/selection-summary.json')
    expected = {(budget, method) for budget in campaign.BUDGETS for method in METHODS.values()}
    if len(summaries) != 20 or {(row['budget_bytes'], row['method']) for row in summaries} != expected:
        raise ValueError('Selection results must cover all twenty method/budget settings')
    base = root / 'prepare/base-db'
    rows = []
    for summary in summaries:
        budget, method = summary['budget_bytes'], summary['method']
        row = {'budget_bytes': budget, 'method': method, 'status': summary['selection_status']}
        if summary['selection_status'] != 'completed':
            rows.append(row)
            publish(output, cfg, rows, baseline, provenance)
            continue
        decision = read(output / 'selections' / str(budget) / method / 'deployment-selection.json')
        selected = decision['selected']
        cid = digest(sorted(selected))[:20] if selected else 'no-index'
        row.update(selected_count=len(selected), selected=selected, configuration_id=cid,
            estimated_storage_bytes=float(Fraction(str(summary['storage_bytes']))),
            model_gain_ratio_to_opt=summary['gain_ratio_to_complete_plan_optimum'],
            model_complete_plan_cost=summary['complete_plan_cost'],
            selection_wall_seconds=summary['selection_wall_seconds'], reused_original_configuration=False,
            reused_evidence_configuration=False)
        campaign.event('reserve_round_configuration_started', budget_bytes=budget, method=method,
                       selected_count=len(selected), configuration_id=cid)
        if not selected:
            deployment, result = {'storage_bytes': 0, 'build_wall_seconds': 0}, baseline
            row['configuration_path'] = str(root / 'baseline')
            row['reused_original_configuration'] = True
        else:
            existing, rejected_sources = None, []
            for path in storage_inputs['configurations_by_id'].get(cid, []):
                prior_folder = Path(path)
                existing, reason = reusable_deployment(prior_folder, selected, builds, budget, guard)
                if existing is not None:
                    measurements = prior_folder / 'measurements'
                    validated = measurements / 'validated.json'
                    if (not validated.is_file() or load(validated).get('status') != 'passed'
                            or any(not (measurements / (query['id'] + '-checkpoint.json')).is_file()
                                   for query in queries)):
                        existing, reason = None, 'incomplete_prior_measurements'
                if existing is not None:
                    break
                rejected_sources.append({'configuration_path': str(prior_folder), 'reason': reason})
            row['prior_configuration_reuse_rejections'] = rejected_sources
            if existing is not None:
                folder = prior_folder
                database, deployment = existing
                row['reused_original_configuration'] = folder.parent == root / 'configurations'
                row['reused_evidence_configuration'] = True
                campaign.event('reserve_round_reusing_evidence_configuration', path=str(folder))
            else:
                folder, stop, rejected = round_folder(output, cid, budget, selected, builds, guard)
                row['round_configuration_reuse_rejections'] = rejected
                if stop is None:
                    try:
                        database, deployment = campaign.deploy(cfg, base, builds, selected, folder, budget, guard)
                    except StorageBudgetExceeded as error:
                        stop = load(folder / 'budget-stop.json') if (folder / 'budget-stop.json').is_file() else {
                            'status': 'budget_exceeded', 'budget_bytes': budget,
                            'actual_storage_bytes': sum(item['value'] for item in error.storage.values()),
                            'candidate_id': error.candidate}
                        if not (folder / 'budget-stop.json').is_file():
                            save(folder / 'budget-stop.json', stop)
                if stop is not None:
                    row.update(status='actual_storage_budget_exceeded', configuration_path=str(folder),
                        actual_storage_bytes=stop['actual_storage_bytes'], evidence=str(folder / 'budget-stop.json'))
                    rows.append(row)
                    publish(output, cfg, rows, baseline, provenance)
                    campaign.event('reserve_round_actual_budget_exceeded', budget_bytes=budget, method=method,
                                   actual_storage_bytes=row['actual_storage_bytes'], path=str(folder))
                    continue
            row['configuration_path'] = str(folder)
            if deployment['storage_bytes'] > budget:
                evidence = output / 'budget-failures' / (str(budget) + '-' + method + '.json')
                save(evidence, {'status': 'actual_storage_budget_exceeded', 'budget_bytes': budget,
                    'configuration_path': str(folder), 'actual_storage_bytes': deployment['storage_bytes']})
                row.update(status='actual_storage_budget_exceeded', actual_storage_bytes=deployment['storage_bytes'],
                           evidence=str(evidence))
                rows.append(row)
                publish(output, cfg, rows, baseline, provenance)
                continue
            try:
                result = campaign.measure(cfg, database, folder / 'measurements', queries, guard,
                                          campaign.targets(builds, selected), baseline=baseline)
            except Exception as error:
                # Any semantic, catalog, snapshot or timing validation failure is fatal.
                row.update(status='measurement_validation_failed', error=str(error),
                           evidence=str(folder / 'measurements/validated.json'))
                rows.append(row)
                publish(output, cfg, rows, baseline, provenance)
                raise
        row.update(status='passed', actual_storage_bytes=deployment['storage_bytes'],
            weighted_total_seconds=result['weighted_total_ms'] / 1000,
            weighted_average_ms=result['weighted_total_ms'] / 100000,
            speedup=baseline['weighted_total_ms'] / result['weighted_total_ms'],
            queries_with_selected_target_in_plan=result['queries_with_selected_target_in_plan'],
            validated_queries=result['validated_queries'], build_wall_seconds=float(deployment['build_wall_seconds']))
        rows.append(row)
        publish(output, cfg, rows, baseline, provenance)
        campaign.event('reserve_round_configuration_completed', **{key: row[key] for key in (
            'budget_bytes', 'method', 'weighted_total_seconds', 'speedup', 'reused_original_configuration')})
    guard.verify(full=True)
    check_original_session(root, cfg)
    for path, expected in storage_inputs['input_sha256'].items():
        if campaign.file_hash(path) != expected:
            raise ValueError('Frozen storage evidence changed during this round: ' + path)
    campaign.require_snapshot(source, cfg['database_snapshot'])
    campaign.require_snapshot(base, load(root / 'prepare/base-db-snapshot.json'))
    immutable(output / 'completed.json', {'version': VERSION, 'rows': len(rows),
        'passed': sum(row['status'] == 'passed' for row in rows),
        'actual_budget_failures': sum(row['status'] == 'actual_storage_budget_exceeded' for row in rows),
        'results_sha256': campaign.file_hash(output / 'results.json')})
    campaign.event('reserve_round_completed', output=str(output), rows=len(rows))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True, help='Original campaign root')
    parser.add_argument('--output', type=Path, help='Defaults to ROOT/metadata-reserve')
    parser.add_argument('--storage-evidence', action='append', type=Path,
                        help='Repeatable completed-candidate storage directory; defaults to ROOT/configurations')
    args = parser.parse_args(argv)
    run(args.root, args.output or args.root / 'metadata-reserve', args.storage_evidence)


if __name__ == '__main__':
    main()
