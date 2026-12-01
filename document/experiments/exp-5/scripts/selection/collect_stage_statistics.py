"""Collect bounded, scoped stage cardinalities, without latency feedback."""
import argparse
import json
import time
from pathlib import Path

from .history import save, sha
from myscripts import measure_index_runtime as runtime
from myscripts.index_stage_statistics import (stage_boundaries, cardinality_query,
    stage_profile, fingerprint, stage_identity, query_parameter_types)


def read(path):
    # Cost-table readers use parse_float=str; parameter identities must retain
    # their JSON scalar types rather than turn floating values into strings.
    return json.loads(Path(path).read_text())


def collect(experiment, base_statistics, output, *, max_queries=128,
            total_timeout_seconds=1800, query_timeout_seconds=180):
    if max_queries <= 0 or total_timeout_seconds <= 0 or query_timeout_seconds <= 0:
        raise ValueError('Stage statistics budgets must be positive')
    experiment, output = Path(experiment).resolve(), Path(output).resolve()
    if output.exists():
        raise ValueError('Use a new stage statistics directory')
    output.mkdir(parents=True)
    source = Path(read(experiment / 'session.json')['database'])
    before = runtime.snapshot(source)
    dataset_fingerprint = fingerprint(before)
    statistics = read(base_statistics)
    config = statistics['selection_statistics']
    if config.get('dataset_fingerprint') != dataset_fingerprint:
        raise ValueError('Base statistics and stage source refer to different data snapshots')
    schema_fingerprint = sha(source / 'graph.yaml')
    if config.get('schema_fingerprint') != schema_fingerprint:
        raise ValueError('Base statistics and stage source refer to different schemas')
    config['dataset_fingerprint'] = dataset_fingerprint
    config['schema_fingerprint'] = schema_fingerprint
    runner = Path('build/examples/cpp/benchmark_index_queries').resolve()
    guard = runtime.EngineGuard(runner)
    policy = read(next(p['policy'] for p in read(experiment / 'unique-policies.json')
                       if not p['selected_count']))
    requests = {r['id']: r for r in read(experiment / 'requests.json')}
    jobs, queries, skipped, seen = {}, [], [], set()
    for request in policy['requests']:
        if request['baseline'].get('online_commands'):
            skipped.append({'request': request['id'], 'reason': 'online_producer_required'})
            continue
        details = requests[request['id']]
        scope = dict(query_id=details['shared_query_id'], parameters=details['parameters'],
                     parameter_types=query_parameter_types(config, details['shared_query_id']),
                     dataset_fingerprint=dataset_fingerprint,
                     schema_fingerprint=config['schema_fingerprint'])
        try:
            boundaries = stage_boundaries(request['baseline']['cypher'])
        except ValueError as error:
            skipped.append({'request': request['id'], 'reason': 'unsupported_stage_scope', 'detail': str(error)})
            continue
        for index, boundary in enumerate(boundaries):
            sid = fingerprint(stage_identity(boundary, **scope))
            if sid in seen:
                continue
            seen.add(sid)
            identifier = request['id'] + ':stage:' + str(index)
            if len(queries) >= max_queries:
                skipped.append({'id': identifier, 'reason': 'max_queries'})
                continue
            jobs[identifier] = {'boundary': boundary, 'scope': scope}
            queries.append({'id': identifier, 'cypher': cardinality_query(boundary),
                            'ordered': False, 'export_rows': True})
    database = output / 'db'
    runtime.clone_owned_database(source, database, 'parameter-conditioned stage cardinalities')
    profiles, failures = {}, []
    started = time.monotonic()
    try:
        for index, query in enumerate(queries):
            remaining = total_timeout_seconds - (time.monotonic() - started)
            if remaining <= 0:
                skipped.extend({'id': rest['id'], 'reason': 'total_timeout_seconds'}
                               for rest in queries[index:])
                break
            raw = runtime.run_batch(runner, database, [query], output, f'stage-{index}',
                                    runs=1, warmup=0, max_rows=1,
                                    timeout=min(query_timeout_seconds, remaining), guard=guard)
            results = raw.get('queries', [])
            result = results[0] if len(results) == 1 else {}
            if (not raw.get('complete') or raw.get('process_status') != 0 or
                    result.get('id') != query['id'] or not result.get('ok') or
                    len(result.get('rows', [])) != 1):
                failures.append({'id': query['id'], 'reason': 'stage_count_failed'})
                continue
            values = result['rows'][0]
            job = jobs[query['id']]
            boundary = job['boundary']
            try:
                if not isinstance(values, list) or len(values) != len(boundary['keys']) + 1:
                    raise ValueError('Unexpected cardinality projection')
                profile = stage_profile(boundary, rows=values[0],
                    ndv=dict(zip(boundary['keys'], values[1:])), **job['scope'], engine_fingerprint=guard.digest)
            except (ValueError, TypeError) as error:
                failures.append({'id': query['id'], 'reason': 'invalid_stage_count', 'detail': str(error)})
                continue
            profile.update({
                'source_query': query['cypher'], 'source_job': query['id'],
                'scope': 'Identical canonical prefix, data snapshot and typed parameter values',
            })
            profiles.setdefault(job['scope']['query_id'], []).append(profile)
        config['query_stage_cardinalities'] = profiles
        config['stage_collection_coverage'] = {'complete': not failures and not skipped,
            'scope': 'Supported DISTINCT and simple grouped WITH boundaries',
            'failures': failures, 'skipped': skipped,
            'max_queries': max_queries, 'total_timeout_seconds': total_timeout_seconds,
            'query_timeout_seconds': query_timeout_seconds}
        guard.verify(full=True)
        if runtime.snapshot(source) != before:
            raise ValueError('Statistics collection changed the source')
        save(output / 'statistics.json', statistics)
        save(output / 'completed.json', {
            'status': 'partial' if failures or skipped else 'completed',
            'profiles': sum(map(len, profiles.values())),
            'queries': len(profiles), 'failures': failures, 'skipped': skipped,
            'source_unchanged': runtime.snapshot(source) == before,
            'engine_digest': guard.digest, 'base_statistics_sha256': sha(base_statistics),
            'requests_sha256': sha(experiment / 'requests.json'),
            'uses_measured_query_latencies': False,
        })
    finally:
        guard.verify(full=True)
        if runtime.snapshot(source) != before:
            raise ValueError('Statistics collection changed the source')
    print({'profiles': sum(map(len, profiles.values())), 'failures': failures}, flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--experiment', required=True, type=Path)
    parser.add_argument('--base-statistics', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--max-queries', type=int, default=128)
    parser.add_argument('--total-timeout-seconds', type=float, default=1800)
    parser.add_argument('--query-timeout-seconds', type=float, default=180)
    args = parser.parse_args()
    collect(args.experiment, args.base_statistics, args.output,
            max_queries=args.max_queries, total_timeout_seconds=args.total_timeout_seconds,
            query_timeout_seconds=args.query_timeout_seconds)
