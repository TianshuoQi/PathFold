"""Measure one explicitly requested manual read in the existing manual catalog."""
import argparse
from pathlib import Path

from myscripts.measure_index_runtime import EngineGuard, run_batch, snapshot, fingerprint
from .history import read, save, sha, valid_raw_timing


def measure(source, catalog, query_name, output, runner):
    source, catalog, output, runner = (Path(p).resolve() for p in (source, catalog, output, runner))
    inputs = read(catalog / 'frozen-inputs.json')
    matches = [q for q in inputs['queries'] if q['name'] == query_name]
    if len(matches) != 1 or not matches[0]['requires']:
        raise ValueError('Exactly one manual-index read must be explicitly named')
    query = matches[0]
    state = read(source / 'manual/build-state.json')
    database = source / 'manual/sandbox-db'
    guard = EngineGuard(runner)
    if guard.digest != state['contract']['engine']:
        raise ValueError('Engine differs from the archived manual experiment')
    before = snapshot(database)
    if [list(r) for r in before] != state['snapshot']:
        raise ValueError('Archived manual catalog changed')
    if not set(query['requires']) <= set(state['selected']):
        raise ValueError('The existing catalog does not contain this read dependency')
    original = read(source / 'manual/manual-report.json')['explicit']['queries'][query['id']]
    if original['status'] != 'measured':
        raise ValueError('A validated matching original baseline is required')
    session = {'query_id': query['id'], 'query_name': query_name, 'cypher': query['explicit'],
        'requires': query['requires'], 'catalog_selected': state['selected'],
        'engine': guard.digest, 'dataset': state['contract']['dataset'],
        'catalog_snapshot': fingerprint(before), 'runs': 5, 'warmup': 1,
        'baseline_source': str(source / 'manual/manual-report.json'),
        'baseline_sha256': sha(source / 'manual/manual-report.json')}
    output.mkdir(parents=True, exist_ok=True)
    if (output / 'session.json').exists() and read(output / 'session.json') != session:
        raise ValueError('Supplement session changed; never repeat timing under changed inputs')
    save(output / 'session.json', session)
    raw = run_batch(runner, database,
        [{'id': query['id'], 'cypher': query['explicit'], 'ordered': False}], output, 'manual-read',
        runs=5, warmup=1, max_rows=1000000, timeout=600, guard=guard,
        resume=True, cache_context=fingerprint(session))
    timing = valid_raw_timing(read(output / 'manual-read-checkpoint.json')['result'],
                              read(output / 'manual-read-input.json'), query['explicit'],
                              original['baseline']['signature'])
    guard.verify(full=True)
    if snapshot(database) != before:
        raise ValueError('The manual catalog changed during read-only timing')
    result = {'status': 'complete', **session, 'timing': timing,
        'typed_result_signature': original['baseline']['signature'],
        'request': str(output / 'manual-read-input.json'), 'request_sha256': sha(output / 'manual-read-input.json'),
        'raw_output': str(output / 'manual-read-output.json'), 'raw_sha256': sha(output / 'manual-read-output.json'),
        'checkpoint': str(output / 'manual-read-checkpoint.json'),
        'checkpoint_sha256': sha(output / 'manual-read-checkpoint.json'),
        'catalog_unchanged': True, 'runtime_measurements_used_for_selection': False,
        'query_texts_timed': 1, 'reused_completed_timing': bool(raw.get('checkpoint_reused'))}
    save(output / 'timing.json', result)
    print(f"Validated {query_name}: {timing['seconds']} seconds (median of 5)", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--catalog', type=Path, required=True)
    parser.add_argument('--query', required=True, help='Exactly one workload query name')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--runner', type=Path, default=Path('build/examples/cpp/benchmark_index_queries'))
    args = parser.parse_args(argv)
    measure(args.source, args.catalog, args.query, args.output, args.runner)
