"""Validate and export an existing Hetionet implicit-rewrite budget round.

This reads archived measurements and filesystem snapshots; it never opens a
database or executes a query. CSV/Cypher exports are published only after the
entire expected budget/method grid passes validation. On failure only the detail
summary is written, and any older exports must be considered invalid.
"""
import argparse
import csv
import json
import math
from pathlib import Path
import re

from . import hetionet_implicit_campaign as campaign
from .select import METHODS, digest, save
from myscripts.index_runtime_batches import (
    INDEX_REWRITE_POLICY, IMPLICIT_INDEX_REWRITE_POLICY, fingerprint)


QUERY_COLUMNS = ['budget_bytes', 'method', 'configuration_id', 'query_id', 'count',
    'baseline_median_ms', 'median_ms', 'weighted_seconds', 'speedup',
    'matched_result', 'plan_mentioned_candidate_ids']


def load(path):
    return json.loads(Path(path).read_text())


def require(condition, message):
    if not condition:
        raise ValueError(message)


def number(value, name, *, positive=False, integer=False):
    require(not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and (value > 0 if positive else value >= 0)
            and (not integer or isinstance(value, int)), 'Invalid ' + name)
    return value


def same_number(actual, expected, name):
    number(actual, name)
    require(math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-8),
            name + ' differs from its evidence')


def validate_measurements(folder, database, cfg, queries, builds, selected, baseline):
    """Recompute all summaries from archived, typed, stable raw samples."""
    folder, database = Path(folder), Path(database)
    require(database.is_dir(), 'Measurement database directory is missing: ' + str(database))
    snapshot = load(folder / 'database-snapshot.json')
    campaign.require_snapshot(database, snapshot)
    saved = load(folder / 'validated.json')
    implicit = baseline is not None
    require(saved.get('status') == 'passed' and not saved.get('failures')
            and saved.get('implicit_rewrite') is implicit
            and saved.get('database') == str(database)
            and saved.get('validated_queries') == 26
            and set(saved.get('queries', {})) == {q['id'] for q in queries},
            'Incomplete measurement summary or wrong measurement context: ' + str(folder))
    targets = campaign.targets(builds, selected)
    context = digest({'experiment': cfg, 'selected_targets': targets,
        'database_snapshot': snapshot, 'baseline_signatures': None if baseline is None else
        {qid: value['signature'] for qid, value in baseline['queries'].items()}})
    total, timed_count, warmup_count, hits = 0.0, 0, 0, set()
    for query in queries:
        qid = query['id']
        request = {'database': str(database), 'queries': [{'id': qid, 'cypher': query['cypher'],
            'ordered': False, 'capture_logical_plan': True}], 'commands': [],
            'runs': cfg['runs'], 'warmup': cfg['warmup'], 'max_rows': 100000,
            'index_rewrite_policy': IMPLICIT_INDEX_REWRITE_POLICY if implicit else INDEX_REWRITE_POLICY}
        raw = load(folder / (qid + '-output.json'))
        checkpoint = load(folder / (qid + '-checkpoint.json'))
        require(load(folder / (qid + '-input.json')) == request
                and checkpoint.get('result') == raw
                and checkpoint.get('key') == fingerprint(
                    [request, cfg['query_timeout_seconds'], context, cfg['engine_digest']]),
                'Measurement input/checkpoint identity differs: ' + qid)
        observed = campaign.measured(raw, cfg['runs'], cfg['warmup'])
        raw_query = raw['queries'][0]
        require(raw_query.get('id') == qid and raw_query.get('catalog_directory') == str(database),
                'Raw query ID or catalog path differs: ' + qid)
        plan = campaign.verify_plan(raw_query, targets, implicit)
        samples = raw_query['samples']
        require(len(samples) == cfg['runs'] + cfg['warmup'], 'Unexpected sample count: ' + qid)
        for sample in samples:
            require(sample.get('phase') in ('warmup', 'timed'), 'Unknown sample phase: ' + qid)
            number(sample.get('elapsed_ms'), 'sample latency: ' + qid, positive=True)
            number(sample.get('row_count'), 'sample row count: ' + qid, integer=True)
            require(all(isinstance(sample.get(key), str)
                        and re.fullmatch('[0-9a-f]{64}', sample[key])
                        for key in ('result_sha256', 'schema_sha256')),
                    'Missing typed result/schema digest: ' + qid)
        require(isinstance(observed['columns'], list) and isinstance(observed['types'], list)
                and len(observed['columns']) == len(observed['types']) > 0,
                'Missing result column/type metadata: ' + qid)
        expected = {**observed, **plan, 'count': query['count'],
            'model_query_id': query['model_query_id'], 'samples': samples,
            'result_matches_baseline': implicit}
        require(all(saved['queries'][qid].get(key) == value for key, value in expected.items()),
                'Validated query summary differs from its samples/plan: ' + qid)
        if baseline is not None:
            require(all(observed[key] == baseline['queries'][qid][key]
                        for key in ('signature', 'columns', 'types', 'row_count')),
                    'Typed result differs from the no-index baseline: ' + qid)
        total += query['count'] * number(observed['median_ms'], 'median latency: ' + qid, positive=True)
        timed_count += sum(sample['phase'] == 'timed' for sample in samples)
        warmup_count += sum(sample['phase'] == 'warmup' for sample in samples)
        hits.update(plan['plan_mentions_selected_candidates'])
    same_number(saved.get('weighted_total_ms'), total, 'Measurement weighted total')
    require(saved.get('used_candidates_in_plans') == sorted(hits)
            and saved.get('queries_with_selected_target_in_plan') == sum(
                bool(q['plan_mentions_selected_candidates']) for q in saved['queries'].values()),
            'Plan-name summary differs from individual query plans')
    return saved, {'timed': timed_count, 'warmup': warmup_count, 'total': timed_count + warmup_count}


def validate_deployment(folder, selected, builds, cfg):
    manifest, deployed = load(folder / 'selected.json'), load(folder / 'build-complete.json')
    require(manifest == {'selected': selected, 'engine_digest': cfg['engine_digest'],
                        'builds_sha256': digest({cid: builds[cid] for cid in selected})}
            and deployed.get('selected') == selected, 'Deployment definition identity differs')
    database = folder / 'database'
    require(database.is_dir(), 'Completed deployment database is missing')
    campaign.require_snapshot(database, deployed['database_snapshot'])
    require(load(folder / 'measurements/database-snapshot.json') == deployed['database_snapshot'],
            'Measurement and completed-build snapshots differ')
    require(set(deployed['storage']) == set(selected), 'Incomplete per-candidate storage evidence')
    storage = sum(number(item['value'], 'candidate storage', integer=True)
                  for item in deployed['storage'].values())
    same_number(deployed['storage_bytes'], storage, 'Completed deployment storage')
    return storage


def index_script(row, builds):
    lines = ['// Hetionet original-query implicit-rewrite index configuration',
        '// Budget bytes: ' + str(row['budget_bytes']), '// Method: ' + row['method'],
        '// Estimated storage bytes: ' + str(row['estimated_storage_bytes']),
        '// Actual charged storage bytes: ' + str(row['actual_storage_bytes']),
        '// Configuration ID: ' + row['configuration_id'], '']
    if not row['selected']:
        lines.append('// No indexes selected; this configuration uses the no-index baseline.')
    for cid in sorted(row['selected']):
        build = builds[cid]
        commands = [command for branch in build['branches'] for command in branch['ddl'] + [branch['fill']]]
        require(commands and commands == build['commands'], 'DDL/FILL command manifest differs: ' + cid)
        require(all(isinstance(command, str) and command.strip() for command in commands),
                'Empty index command: ' + cid)
        lines.extend(['// Candidate: ' + cid, *[command.rstrip().rstrip(';') + ';' for command in commands], ''])
    return '\n'.join(lines) + '\n'


def export(root):
    """Return the validation summary; write normal exports only on full success."""
    root = Path(root).resolve()
    summary = {'status': 'failed', 'root': str(root), 'failures': [], 'expected_groups': 0,
        'observed_groups': 0, 'declared_passed_groups': 0, 'validated_passed_groups': 0,
        'unique_configurations': 0, 'selected_union_candidate_count': 0,
        'groups_with_26_queries_validated': 0, 'groups_with_actual_storage_within_budget': 0,
        'actual_samples': {'timed': 0, 'warmup': 0, 'total': 0},
        'sample_counting': 'Each distinct configuration evidence path is counted once; includes baseline.',
        'exports': None}
    query_rows, scripts, configurations, selected_union = [], {}, {}, set()
    try:
        document = load(root / 'results.json')
        cfg = document['configuration']
        source = Path(document['budget_round']['source_campaign']).resolve()
        summary['source_campaign'] = str(source)
        queries, builds = load(source / 'workload.json'), load(source / 'plans/native-builds.json')
        require(len(queries) == 26 and len({q['id'] for q in queries}) == 26
                and sum(number(q['count'], 'query count', positive=True, integer=True) for q in queries) == 100000,
                'Expected 26 distinct original queries with 100000 total requests')
        require(all(isinstance(q['id'], str) and re.fullmatch('[A-Za-z0-9_-]+', q['id']) for q in queries),
                'Invalid workload query ID')
        number(cfg['runs'], 'timed runs', positive=True, integer=True)
        number(cfg['warmup'], 'warmup runs', integer=True)
        expected = {(number(b, 'budget', integer=True), METHODS[m])
                    for b in cfg['budgets_bytes'] for m in cfg['methods']}
        summary['expected_groups'] = len(expected)
        rows = document['results']
        summary['observed_groups'] = len(rows)
        summary['declared_passed_groups'] = sum(row.get('status') == 'passed' for row in rows)
        observed = [(row.get('budget_bytes'), row.get('method')) for row in rows]
        require(len(observed) == len(set(observed)) and set(observed) == expected,
                'Results do not cover each expected budget/method exactly once')
        base_folder, base_database = source / 'baseline', source / 'prepare/base-db'
        require(load(source / 'prepare/base-db-snapshot.json') == load(base_folder / 'database-snapshot.json'),
                'Baseline measurement snapshot differs from the prepared baseline')
        baseline, baseline_samples = validate_measurements(
            base_folder, base_database, cfg, queries, builds, [], None)
        same_number(document['baseline_weighted_total_ms'], baseline['weighted_total_ms'], 'Baseline weighted total')
        cache = {str(base_folder.resolve()): ([], baseline, baseline_samples, 0)}
        for row in rows:
            budget, method = row['budget_bytes'], row['method']
            try:
                require(row.get('status') == 'passed', 'Configuration status is ' + str(row.get('status')))
                selected = row['selected']
                require(isinstance(selected, list) and len(selected) == len(set(selected))
                        and all(cid in builds for cid in selected)
                        and row['selected_count'] == len(selected), 'Invalid selected candidate list')
                selected = sorted(selected)
                require(row['configuration_id'] == (digest(selected)[:20] if selected else 'no-index'),
                        'Configuration ID differs from selected candidates')
                folder = Path(row['configuration_path']).resolve()
                key = str(folder)
                require(bool(selected) or folder == base_folder.resolve(), 'Empty selection does not reference baseline')
                if key not in cache:
                    storage = validate_deployment(folder, selected, builds, cfg)
                    measured, samples = validate_measurements(folder / 'measurements', folder / 'database',
                        cfg, queries, builds, selected, baseline)
                    cache[key] = (selected, measured, samples, storage)
                cached_selection, measured, samples, storage = cache[key]
                require(cached_selection == selected, 'One evidence path refers to different selected sets')
                number(row['estimated_storage_bytes'], 'estimated storage')
                require(row['estimated_storage_bytes'] <= budget, 'Estimated storage exceeds budget')
                same_number(row['actual_storage_bytes'], storage, 'Actual storage')
                require(storage <= budget, 'Actual storage exceeds budget')
                same_number(row['weighted_total_seconds'], measured['weighted_total_ms'] / 1000, 'Weighted seconds')
                same_number(row['weighted_average_ms'], measured['weighted_total_ms'] / 100000, 'Weighted average')
                same_number(row['speedup'], baseline['weighted_total_ms'] / measured['weighted_total_ms'], 'Speedup')
                require(row['validated_queries'] == 26 and row['queries_with_selected_target_in_plan']
                        == measured['queries_with_selected_target_in_plan'], 'Row query/plan counts differ')
                script = index_script(row, builds)
                for query in queries:
                    qid = query['id']
                    result, base = measured['queries'][qid], baseline['queries'][qid]
                    query_rows.append({'budget_bytes': budget, 'method': method,
                        'configuration_id': row['configuration_id'], 'query_id': qid, 'count': query['count'],
                        'baseline_median_ms': base['median_ms'], 'median_ms': result['median_ms'],
                        'weighted_seconds': query['count'] * result['median_ms'] / 1000,
                        'speedup': base['median_ms'] / result['median_ms'], 'matched_result': True,
                        'plan_mentioned_candidate_ids': json.dumps(result['plan_mentions_selected_candidates'])})
                scripts[str(budget) + '-' + method + '.cypher'] = script
                configurations[key] = {'configuration_id': row['configuration_id'],
                    'configuration_path': key, 'selected': selected, 'actual_samples': samples}
                selected_union.update(selected)
                summary['validated_passed_groups'] += 1
            except (OSError, ValueError, KeyError, TypeError) as error:
                summary['failures'].append({'budget_bytes': budget, 'method': method, 'error': str(error)})
    except (OSError, ValueError, KeyError, TypeError) as error:
        summary['failures'].append({'error': str(error)})
    summary.update(unique_configurations=len(configurations),
        selected_union_candidate_count=len(selected_union), selected_union_candidates=sorted(selected_union),
        groups_with_26_queries_validated=summary['validated_passed_groups'],
        groups_with_actual_storage_within_budget=summary['validated_passed_groups'],
        configurations=list(configurations.values()))
    summary['actual_samples'] = {phase: sum(c['actual_samples'][phase] for c in configurations.values())
                                 for phase in ('timed', 'warmup', 'total')}
    if not summary['failures']:
        with (root / 'query-results.csv').open('w', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=QUERY_COLUMNS)
            writer.writeheader()
            writer.writerows(query_rows)
        (root / 'indexes').mkdir(exist_ok=True)
        for name, text in scripts.items():
            (root / 'indexes' / name).write_text(text)
        summary.update(status='passed', query_result_rows=len(query_rows),
            exports={'queries': 'query-results.csv', 'indexes': ['indexes/' + name for name in sorted(scripts)]})
    save(root / 'detail-summary.json', summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True, help='Completed budget-round directory')
    args = parser.parse_args(argv)
    summary = export(args.root)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
