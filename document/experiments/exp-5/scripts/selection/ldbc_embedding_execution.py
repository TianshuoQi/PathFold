"""SF1 correctness and allocated-space checks for manual embedding witnesses.

Uses existing automatically generated definitions/plans. Manual definitions are
only comparison expectations. Query observations here are correctness evidence;
they never enter the original latency report or its selection inputs.
"""
import argparse
import copy
from fractions import Fraction as F
import json
from pathlib import Path

import yaml

from .history import read, save, sha, write_csv
from .ldbc import freeze, input_paths
from .optimizer import evaluate
from myscripts import measure_index_runtime as runtime
from myscripts.audit_manual_candidate_coverage import digest as definition_digest
from myscripts.index_native_materialization import native_realizations
from myscripts.validate_manual_candidate_values import export_query
from myscripts.measure_frozen_index_policy import read_snapshot, runner_job


def signature(raw, identifier):
    if raw.get('complete') is not True or raw.get('process_status') != 0:
        raise ValueError('Incomplete validation query: ' + identifier)
    row, = [q for q in raw['queries'] if q['id'] == identifier]
    sample, = row['samples']
    if row.get('ok') is not True or sample.get('ok') is not True:
        raise ValueError('Failed validation query: ' + identifier)
    return {'rows': sample['row_count'], 'bag_sha256': sample['result_sha256'],
            'columns': row['columns'], 'types': row['types']}


def prepare(experiment, model_folder, output):
    experiment, model_folder, output = map(lambda p: Path(p).resolve(), (experiment, model_folder, output))
    if output.exists():
        raise ValueError('Use a new execution verification directory')
    output.mkdir(parents=True)
    session = read(experiment / 'session.json')
    paths = input_paths(Path(session['source']), Path(session['database']))
    enumeration = json.loads(paths['enumeration'].read_text())
    native = read(paths['native'])
    schema = yaml.safe_load(paths['schema'].read_text())
    primary = {n['type_name']: n['primary_keys'][0] for n in schema['schema']['vertex_types']}
    generated, accesses, builds, rejected = native_realizations(enumeration, primary)
    priced = {c['id']: c for c in native['candidates']}
    for c in generated['candidates']:
        for key in ('source_query', 'definition_key', 'keys', 'columns', 'nodes', 'storage'):
            if c[key] != priced[c['id']][key]:
                raise ValueError('Regenerated physical definition differs from priced input')
    definitions_path = experiment.parent / 'definitions-final/audit.json'
    definitions = json.loads(definitions_path.read_text())
    if definitions['inputs']['enumeration_sha256'] != definition_digest(enumeration):
        raise ValueError('Definition correspondence belongs to another enumeration')
    catalog = json.loads(Path(definitions['input_files']['manual_catalog']).read_text())
    if definitions['inputs']['manual_catalog_sha256'] != definition_digest(catalog):
        raise ValueError('Manual catalog changed')
    manual_shared = read(paths['manual_shared'])
    coverage = read(model_folder / 'report.json')
    for p, digest in coverage['input_sha256'].items():
        if sha(p) != digest:
            raise ValueError('Model coverage inputs changed')
    patterns = {r['pattern']: r for r in coverage['patterns']}
    frozen = output / 'frozen'
    save(frozen / 'session.json', session)
    for name in ('requests.json', 'automatic/problem.json', 'manual/problem.json'):
        save(frozen / name, read(experiment / name))
    save(frozen / 'manual/selection/selection-summary.json', [])
    automatic = read(experiment / 'automatic/problem.json')
    summary = []
    for row in coverage['selected_budget_configurations']:
        b = row['budget_bytes']
        witness = patterns[row['pattern']]
        if not row['all_query_cost_thresholds_fit_budget']:
            continue
        current = copy.deepcopy(automatic)
        current['budget_bytes'] = b
        decision = evaluate(current, witness['selected'])
        if not decision['feasible']:
            raise ValueError('Coverage witness is not feasible')
        chosen = {q['query']: q for q in witness['query_witnesses']}
        for q in decision['query_plans']:
            q.update(plan=chosen[q['query']]['plan'], cost=chosen[q['query']]['cost'])
        decision['selection_purpose'] = 'correctness_only_manual_cost_coverage_witness'
        save(frozen / f'automatic/selection/{b}/embedding-witness/deployment-selection.json', decision)
        summary.append({'budget_bytes': b, 'method': 'embedding-witness'})
    save(frozen / 'automatic/selection/selection-summary.json', summary)
    freeze(frozen)
    matches = {r['manual_id']: r['matches'][0] for r in definitions['rows']}
    counterpart_ids = {m['automatic_id'] + '-native' for m in matches.values()}
    cover_ids = {i for row in coverage['selected_budget_configurations'] for i in row['selected']}
    if (counterpart_ids | cover_ids) & set(rejected):
        raise ValueError('Unbuildable counterpart or coverage witness')
    save(output / 'preparation.json', {'experiment': str(experiment), 'model_folder': str(model_folder),
         'session': session, 'counterparts': matches, 'manual_units': catalog['candidates'],
         'manual_builds': manual_shared['builds'], 'manual_build_order': manual_shared['build_order'],
         'native_builds': {i: builds[i] for i in sorted(counterpart_ids | cover_ids)},
         'counterpart_ids': sorted(counterpart_ids), 'cover_ids': sorted(cover_ids),
         'definition_audit_sha256': sha(definitions_path), 'model_report_sha256': sha(model_folder / 'report.json'),
         'automatic_pool_modified': False, 'manual_sql_used_to_generate_candidates': False,
         'validation_only': True})
    print({'prepared': str(output), 'counterparts': len(counterpart_ids), 'cover_views': len(cover_ids)}, flush=True)


def execute(output, *, timeout=600):
    output = Path(output).resolve()
    if (output / 'execution.json').exists():
        raise ValueError('An execution attempt already exists; inspect it before any repetition')
    p = read(output / 'preparation.json')
    experiment = Path(p['experiment'])
    runner = Path('build/examples/cpp/benchmark_index_queries').resolve()
    guard = runtime.EngineGuard(runner)
    if guard.digest != p['session']['engine_fingerprint']:
        raise ValueError('Engine changed since the original measured campaign')
    original_source = Path(p['session']['database'])
    source_before = runtime.snapshot(original_source)
    if runtime.fingerprint(source_before) != p['session']['source_dataset_fingerprint']:
        raise ValueError('Original dataset changed')
    policies = read(experiment / 'unique-policies.json')
    base, = [x for x in policies if not x['selected_count']]
    full_manual = max((x for x in policies if x['pool'] == 'manual'), key=lambda x: x['selected_count'])
    references = {}
    for name, item in [('baseline', base), ('manual', full_manual)]:
        folder = experiment / 'measurements' / item['id']
        database = Path(read(folder / 'deployment-adoption.json')['sandbox'])
        if read_snapshot(database) != read(folder / 'measurement-state.json')['sandbox_snapshot']:
            raise ValueError('Completed measured reference changed')
        references[name] = {'database': database, 'snapshot': runtime.snapshot(database)}
    report = {'status': 'running', 'validation_only': True, 'performance_report_modified': False,
              'engine': guard.digest, 'materialized_values': [], 'query_equivalence': [], 'storage': [],
              'raw_attempts': [], 'source_fingerprint': p['session']['source_dataset_fingerprint']}
    def record(): save(output / 'execution.json', report)
    record()
    def run(database, folder, stem, *, queries=(), commands=(), max_rows=20000000):
        folder.mkdir(parents=True, exist_ok=True)
        ip = folder / (stem + '-input.json')
        if ip.exists():
            raise ValueError('Refuse to repeat a validation attempt: ' + str(ip))
        report['raw_attempts'].append(str(ip));record()
        raw = runtime.run_batch(runner, database, list(queries), folder, stem, commands=commands,
                                runs=1, warmup=0, max_rows=max_rows, timeout=timeout, guard=guard)
        save(folder / (stem + '-result.json'), raw)
        if raw.get('complete') is not True or raw.get('process_status') != 0:
            raise ValueError('Incomplete validation batch: ' + str(ip))
        return raw
    try:
        manual_db, auto_db = output / 'manual-db', output / 'automatic-union-db'
        runtime.clone_owned_database(references['manual']['database'], manual_db, 'manual value validation only')
        missing = sorted(set(p['manual_builds']) - set(read(Path(full_manual['policy']))['selected']))
        for mid in p['manual_build_order']:
            if mid in missing:
                run(manual_db, output / 'manual-builds', mid, commands=p['manual_builds'][mid]['commands'])
        runtime.clone_owned_database(references['baseline']['database'], auto_db, 'automatic value/query validation only')
        for number, cid in enumerate(sorted(p['native_builds'])):
            run(auto_db, output / 'automatic-builds', cid, commands=p['native_builds'][cid]['commands'])
            print({'built_union_view': cid, 'completed': number + 1, 'total': len(p['native_builds'])}, flush=True)
        units = {u['id']: u for u in p['manual_units']}
        comparisons = [(mid, match, match['automatic_id'] + '-native')
                       for mid, match in p['counterparts'].items()]
        # This cost-coverage witness uses an additional non-DISTINCT root
        # mapping. Verify its full bag too; empty BI17 outputs cannot do that.
        root_witness = 'I-ff39a1243c6ce60d-native'
        if root_witness in p['cover_ids']:
            comparisons.append(('M-root_forum', p['counterparts']['M-root_forum'], root_witness))
        cached_manual_signatures = {}
        for mid, match, cid in comparisons:
            recipe = match['comparison_recipe']
            signatures = {}
            for arm, db, branches in [('manual', manual_db, None),
                    ('automatic', auto_db, p['native_builds'][cid]['branches'])]:
                if arm == 'manual' and mid in cached_manual_signatures:
                    signatures[arm] = cached_manual_signatures[mid]
                    continue
                sql = export_query(units[mid], recipe, branches=branches)
                raw = run(db, output / 'values', arm + '-' + mid + '-' + cid, queries=[
                    {'id': 'values', 'cypher': sql, 'ordered': False, 'export_rows': False}])
                signatures[arm] = signature(raw, 'values')
                if arm == 'manual':
                    cached_manual_signatures[mid] = signatures[arm]
            status = 'passed' if signatures['manual'] == signatures['automatic'] and signatures['manual']['rows'] else 'failed'
            report['materialized_values'].append({'manual_id': mid, 'automatic_id': cid, 'status': status,
                'signatures': signatures, 'scope': 'Complete typed key/value bags on this immutable SF1 snapshot; declared absent-group defaults applied explicitly'})
            record(); print({'value_comparison': mid, 'status': status, 'rows': signatures['manual']['rows']}, flush=True)
        # Run each distinct non-baseline generated request once for correctness.
        # Existing baselines supply complete ordered results/column contracts.
        baseline_measurements = read(experiment / 'measurements' / base['id'] / 'measurements.json')
        baseline_folder = experiment / 'measurements' / base['id']
        baseline_columns = {}
        for file in baseline_folder.glob('baseline-*-output.json'):
            raw = read(file)
            for q in raw.get('queries', []):
                if q.get('ok'):
                    baseline_columns[q['id']] = q['columns']
        seen = {}
        for item in read(output / 'frozen/unique-policies.json'):
            policy = read(Path(item['policy']))
            for request in policy['requests']:
                if not request['selected_plan_id']:
                    continue
                job = runner_job(request, 'selected', columns=baseline_columns[request['id']])
                job['export_rows'] = False
                key = runtime.fingerprint(job)
                if key in seen:
                    seen[key]['policies'].append(item['id'])
                    continue
                raw = run(auto_db, output / 'queries', key, queries=[job], max_rows=100000)
                actual = signature(raw, request['id'])
                expected = baseline_measurements[request['id']]['baseline_signature']
                q, = raw['queries'];sample, = q['samples']
                actual_legacy = [sample['row_count'], sample['result_sha256'], sample['schema_sha256']]
                row = {'request_id': request['id'], 'plan': request['selected_plan_id'],
                       'status': 'passed' if actual_legacy == expected else 'failed',
                       'signature': actual, 'baseline_signature': expected, 'policies': [item['id']],
                       'source': 'Existing automatically generated and priced plan; no manual query transplant'}
                seen[key] = row;report['query_equivalence'].append(row);record()
                print({'query_validation': request['id'], 'status': row['status']}, flush=True)
        # Build each distinct coverage set independently and check real allocation.
        coverage = read(Path(p['model_folder']) / 'report.json')['selected_budget_configurations']
        groups = {}
        for row in coverage:
            groups.setdefault(tuple(row['selected']), []).append(row)
        for number, (selected, rows) in enumerate(groups.items()):
            if not selected:
                growth = {'allocated_file_growth_bytes': 0, 'file_growth_bytes': {}}
            else:
                folder = output / 'storage' / str(number);folder.mkdir(parents=True)
                db = folder / 'db'
                runtime.clone_owned_database(references['baseline']['database'], db, 'coverage witness storage only')
                run(db, folder, 'normalize', commands=['RETURN 1'])
                before = runtime.allocation_snapshot(db)
                for cid in selected:
                    run(db, folder, cid, commands=p['native_builds'][cid]['commands'])
                run(db, folder, 'checkpoint-open', commands=['RETURN 1'])
                after = runtime.allocation_snapshot(db)
                save(folder / 'before-allocation.json', before);save(folder / 'after-allocation.json', after)
                growth = runtime.allocation_growth(before, after)
                save(folder / 'allocation-growth.json', growth)
            for row in rows:
                report['storage'].append({'budget_bytes': row['budget_bytes'], 'selected': list(selected),
                     'estimated_bytes': row['minimum_automatic_bytes'],
                     'actual_bytes': growth['allocated_file_growth_bytes'],
                     'actual_budget_feasible': growth['allocated_file_growth_bytes'] <= row['budget_bytes'],
                     'scope': 'Independent clone of completed common baseline; positive allocated-file growth after builds and reopening; not additive estimates'})
            record();print({'storage_configuration': number, 'actual_bytes': growth['allocated_file_growth_bytes']}, flush=True)
        # Isolate the smallest model counterexample in actual allocated bytes.
        # These are build/correctness observations, not new performance samples.
        isolated = {}
        mid = 'M-person_like_count'
        cid = p['counterparts'][mid]['automatic_id'] + '-native'
        for arm in ('manual', 'automatic'):
            folder = output / 'isolated-person-like-count' / arm;folder.mkdir(parents=True)
            db = folder / 'db'
            runtime.clone_owned_database(references['baseline']['database'], db, 'isolated storage validation')
            run(db, folder, 'normalize', commands=['RETURN 1'])
            before = runtime.allocation_snapshot(db)
            commands = p['manual_builds'][mid]['commands'] if arm == 'manual' else p['native_builds'][cid]['commands']
            run(db, folder, 'build', commands=commands)
            run(db, folder, 'checkpoint-open', commands=['RETURN 1'])
            after = runtime.allocation_snapshot(db)
            growth = runtime.allocation_growth(before, after)
            save(folder / 'before-allocation.json', before);save(folder / 'after-allocation.json', after)
            save(folder / 'allocation-growth.json', growth)
            sql = export_query(units[mid], p['counterparts'][mid]['comparison_recipe'],
                               branches=None if arm == 'manual' else p['native_builds'][cid]['branches'])
            raw = run(db, folder, 'values', queries=[{'id': 'values', 'cypher': sql,
                       'ordered': False, 'export_rows': False}])
            isolated[arm] = {'actual_bytes': growth['allocated_file_growth_bytes'],
                             'signature': signature(raw, 'values')}
        report['isolated_person_like_count'] = isolated
        report['status'] = 'completed'
    finally:
        guard.verify(full=True)
        report['engine_unchanged'] = True
        report['original_source_unchanged'] = runtime.snapshot(original_source) == source_before
        report['measured_references_unchanged'] = all(runtime.snapshot(v['database']) == v['snapshot'] for v in references.values())
        record()


def direct_reads(output, *, timeout=600):
    """Check the literal unit correspondence, including the non-improving BI9 read."""
    output = Path(output).resolve()
    p = read(output / 'preparation.json')
    experiment = Path(p['experiment'])
    target = output / 'direct-correspondence'
    if target.exists():
        raise ValueError('Direct correspondence validation must use a new directory')
    target.mkdir(parents=True)
    manifest = read(experiment / 'deployment-manifest.json')
    manual = next(x for x in manifest if x['pool'] == 'manual' and x['method'] == 'plan-exact'
                  and x['budget_bytes'] == p['session']['nonbinding_budget_bytes'])
    original_manual_policy = read(Path(manual['policy']))
    selected = sorted({p['counterparts'][mid]['automatic_id'] + '-native'
                       for mid in original_manual_policy['selected']})
    automatic, manual_model = read(experiment / 'automatic/problem.json'), read(experiment / 'manual/problem.json')
    automatic['budget_bytes'] = 315432984
    decision = evaluate(automatic, selected)
    assert decision['feasible']
    aq = {q['id']: q for q in automatic['queries']}
    mq = {q['id']: q for q in manual_model['queries']}
    for q in decision['query_plans']:
        if not mq[q['query']]['plans']:
            q.update(plan=None, cost=q['baseline_cost'])
            continue
        possible = [v for v in aq[q['query']]['plans'] if set(v['requires']) <= set(selected)]
        if not possible:
            raise ValueError('No generated complete query for direct counterparts: ' + q['query'])
        plan = min(possible, key=lambda v: (F(v['cost']), v['id']))
        q.update(plan=plan['id'], cost=plan['cost'])
    frozen = target / 'frozen'
    session = copy.deepcopy(p['session']);session['budgets_bytes'] = [315432984]
    save(frozen / 'session.json', session)
    for name in ('requests.json', 'automatic/problem.json', 'manual/problem.json'):
        save(frozen / name, read(experiment / name))
    save(frozen / 'manual/selection/selection-summary.json', [])
    save(frozen / 'automatic/selection/selection-summary.json',
         [{'budget_bytes': 315432984, 'method': 'direct-correspondence-validation'}])
    save(frozen / 'automatic/selection/315432984/direct-correspondence-validation/deployment-selection.json', decision)
    freeze(frozen)
    item, = read(frozen / 'unique-policies.json');policy = read(Path(item['policy']))
    baseline, = [x for x in read(experiment / 'unique-policies.json') if not x['selected_count']]
    reference = experiment / 'measurements' / baseline['id']
    database = Path(read(reference / 'deployment-adoption.json')['sandbox'])
    before_reference = runtime.snapshot(database)
    if read_snapshot(database) != read(reference / 'measurement-state.json')['sandbox_snapshot']:
        raise ValueError('Baseline reference changed')
    runner = Path('build/examples/cpp/benchmark_index_queries').resolve();guard = runtime.EngineGuard(runner)
    if guard.digest != p['session']['engine_fingerprint']:
        raise ValueError('Engine changed')
    db = target / 'db'
    runtime.clone_owned_database(database, db, 'direct logical correspondence correctness/space only')
    raw_dir = target / 'raw';raw_dir.mkdir()
    def run(stem, *, commands=(), queries=()):
        raw = runtime.run_batch(runner, db, list(queries), raw_dir, stem, commands=commands,
                                runs=1, warmup=0, timeout=timeout, max_rows=100000, guard=guard)
        save(raw_dir / (stem + '-result.json'), raw)
        if raw.get('complete') is not True or raw.get('process_status') != 0:
            raise ValueError('Direct correspondence batch failed: ' + stem)
        return raw
    report = {'status': 'running', 'validation_only': True, 'selected': selected,
              'estimated_bytes': decision['size_bytes'], 'queries': [],
              'manual_policy': manual['policy'], 'manual_policy_sha256': sha(manual['policy'])}
    save(target / 'report.json', report)
    run('normalize', commands=['RETURN 1']);before = runtime.allocation_snapshot(db)
    for cid in policy['build_order']:
        run(cid, commands=policy['builds'][cid]['commands'])
    columns = {}
    for file in reference.glob('baseline-*-output.json'):
        for q in read(file).get('queries', []):
            if q.get('ok'):columns[q['id']] = q['columns']
    expected = read(reference / 'measurements.json')
    for request in policy['requests']:
        if not request['selected_plan_id']:
            continue
        job = runner_job(request, 'selected', columns=columns[request['id']]);job['export_rows'] = False
        raw = run(request['id'], queries=[job]);actual = signature(raw, request['id'])
        q, = raw['queries'];sample, = q['samples']
        good = [sample['row_count'], sample['result_sha256'], sample['schema_sha256']] == expected[request['id']]['baseline_signature']
        report['queries'].append({'request_id': request['id'], 'plan': request['selected_plan_id'],
                                   'status': 'passed' if good else 'failed', 'signature': actual})
        save(target / 'report.json', report)
        print({'direct_query': request['id'], 'passed': good}, flush=True)
    run('checkpoint-open', commands=['RETURN 1']);after = runtime.allocation_snapshot(db)
    growth = runtime.allocation_growth(before, after)
    save(target / 'before-allocation.json', before);save(target / 'after-allocation.json', after)
    save(target / 'allocation-growth.json', growth)
    guard.verify(full=True)
    report.update(status='completed', actual_bytes=growth['allocated_file_growth_bytes'],
                  fits_300_820_mib_actual=growth['allocated_file_growth_bytes'] <= 315432984,
                  engine_unchanged=True, measured_baseline_unchanged=runtime.snapshot(database) == before_reference,
                  baseline_fallback_request_count=len(policy['requests'])-len(report['queries']))
    save(target / 'report.json', report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['prepare', 'execute', 'direct'])
    parser.add_argument('--experiment', type=Path)
    parser.add_argument('--model', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--timeout', type=int, default=600)
    args = parser.parse_args()
    if args.stage == 'prepare':
        prepare(args.experiment, args.model, args.output)
    elif args.stage == 'execute':
        execute(args.output, timeout=args.timeout)
    else:
        direct_reads(args.output, timeout=args.timeout)


if __name__ == '__main__':
    main()
