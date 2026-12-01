#!/usr/bin/env python3
"""Measure execution for every small-graph Exp3 case in isolated processes."""
import argparse
import gc
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

DOCS = Path(os.environ.get('PATHFOLD_EXPERIMENT_DOCS', 'PathFold-experiment-docs'))
NEUG = Path(__file__).resolve().parents[2]
BUILD = Path(os.environ.get('PATHFOLD_BUILD_DIR', NEUG / 'build'))
ROOT = Path(os.environ.get('NEUG_SMALL_WORKLOAD_ROOT', '/tmp/neug_small_workloads'))
DB = {'bi': 'bi20', 'lsqb': 'lsqb', 'finbench': 'finbench', 'tpch': 'tpch'}


def worker(args):
    from neug.database import Database
    db = Database(db_path=str(args.db), mode='r', max_thread_num=8)
    conn = db.connect()
    try:
        sql = args.sql.read_text()
        sql = f'// runtime-{args.mode}\n' + sql
        samples = []
        rows = []
        # Warmup counts alone are not enough for the rewritten plans: their
        # fill columns and edge tables are first-touch faulted in, which can
        # take more iterations than a fixed small count. Keep warming until
        # the configured iteration count and wall-clock floor are both met.
        warmup_floor_ms = 100.0
        warmup_deadline = time.perf_counter() + warmup_floor_ms / 1e3
        index = 0
        while index < args.warmups or time.perf_counter() < warmup_deadline:
            rows = list(conn.execute(sql, access_mode='read', num_threads=8))
            index += 1
        for _ in range(args.runs):
            start = time.perf_counter_ns()
            rows = list(conn.execute(sql, access_mode='read', num_threads=8))
            elapsed = (time.perf_counter_ns() - start) / 1e6
            samples.append(elapsed)
        print(json.dumps({'rows': len(rows), 'median_ms': statistics.median(samples),
                          'samples_ms': samples}, default=str))
    finally:
        conn.close()
        db._connections.clear()
        del conn
        gc.collect()
        db.close()


def main(args):
    sys.path.insert(0, str(DOCS / 'scripts/benchmark'))
    import neug_experiment as exp
    cases = json.loads(args.manifest.read_text())['cases']
    if args.case:
        cases = [case for case in cases if case['id'] in args.case]
    args.results.mkdir(parents=True, exist_ok=True)
    args.work.mkdir(parents=True, exist_ok=True)
    identity = {'root': str(NEUG), 'build_dir': str(BUILD),
                'runner': str(BUILD / 'examples/cpp/query_runner')}
    original_environment = exp.environment
    def static_environment(identity, *, build=False):
        env = original_environment(identity, build=build)
        env['NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS'] = '1'
        return env
    exp.environment = static_environment
    for case in cases:
        output = args.results / (case['id'] + '.json')
        if output.exists():
            print('reused', case['id'], flush=True)
            continue
        source = ROOT / DB[case['workload']] / 'db'
        setup = ROOT / 'manifest45/setups' / (case['id'] + '.cypher')
        try:
            with tempfile.TemporaryDirectory(prefix=case['id'] + '-', dir=args.work) as temp:
                temporary = Path(temp)
                indexed = temporary / 'indexed'
                shutil.copytree(source, indexed)
                (indexed / 'neugdb.lock').unlink(missing_ok=True)
                exp.native(identity, indexed, setup.read_text(), temporary / 'construction')
                readings = {}
                for mode in ('off', 'on'):
                    # Compare the same query text in both modes. A separate
                    # baseline_sql_path is only an independent correctness oracle.
                    query = args.manifest.parent / case['sql_path']
                    env = static_environment(identity)
                    env['NEUG_DISABLE_INDEX_REWRITE'] = '1' if mode == 'off' else '0'
                    process = subprocess.run([sys.executable, str(Path(__file__).resolve()),
                                              '--worker', '--db', str(indexed), '--sql', str(query), '--mode', mode,
                                              '--warmups', str(args.warmups), '--runs', str(args.runs)],
                                             env=env, text=True, capture_output=True, timeout=args.timeout)
                    if process.returncode:
                        raise RuntimeError(f'{mode} worker exit {process.returncode}: {process.stderr[-1000:]}')
                    readings[mode] = json.loads(process.stdout.strip().splitlines()[-1])
                record = {'case': case['id'], 'workload': case['workload'], 'query': case['query'],
                          'baseline_median_ms': readings['off']['median_ms'],
                          'rewritten_median_ms': readings['on']['median_ms'],
                          'speedup': readings['off']['median_ms'] / readings['on']['median_ms'],
                          'baseline_rows': readings['off']['rows'], 'rewritten_rows': readings['on']['rows'],
                          'samples': readings}
                output.write_text(json.dumps(record, indent=2) + '\n')
                print('timed', case['id'], f"{record['speedup']:.2f}x", flush=True)
        except Exception as error:
            (args.results / (case['id'] + '.error.json')).write_text(json.dumps({'case': case['id'], 'error': str(error)}, indent=2) + '\n')
            print('FAILED', case['id'], str(error)[-400:], flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--worker', action='store_true')
    parser.add_argument('--db', type=Path)
    parser.add_argument('--sql', type=Path)
    parser.add_argument('--mode')
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--case', action='append')
    parser.add_argument('--results', type=Path)
    parser.add_argument('--work', type=Path)
    parser.add_argument('--warmups', type=int, default=5)
    parser.add_argument('--runs', type=int, default=20)
    parser.add_argument('--timeout', type=int, default=180)
    options = parser.parse_args()
    if options.worker:
        worker(options)
    else:
        main(options)
