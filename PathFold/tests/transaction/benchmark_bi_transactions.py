#!/usr/bin/env python3
"""Compare serial TP throughput on disposable copies, with all 18 BI indexes.

Each transaction extends the same history within one run. A repeat or variant
starts from a fresh copy. TPS is the reciprocal of mean latency, not the mean
of individual reciprocals. Run --help or read BI_TRANSACTION_BENCHMARK.md.
"""
import argparse
import collections
import csv
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from prepare_bi_index_samples import definitions

REPO = Path(__file__).resolve().parents[2]
WORK = Path(os.environ.get('PATHFOLD_WORK_DIR', 'work'))
DEFAULT_HISTORY = WORK / 'transactions/generated/bi_sf10_20121129/transactions.jsonl'
DEFAULT_SOURCE = Path(os.environ.get('PATHFOLD_DATA_DIR', 'data')) / 'bi_sf10'
DEFAULT_RUNS = WORK / 'transactions/runs'
NS = 1_000_000_000


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def sha256(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(chunk)
    return result.hexdigest()


def maintainable_definitions(end_date):
    all_definitions = definitions(end_date)
    targets = [t for t in all_definitions['targets'] if t['required']]
    required = {t['target'] for t in targets}
    # Include each accepted owner's setup in its original order. Excluded-only
    # owners (BI4 and BI20) contribute neither FILL nor their SET/DDL statements.
    owners = {b['owner'] for b in all_definitions['build'] if b['target'] in required}
    build = [b for b in all_definitions['build'] if b['owner'] in owners and
             (not b['target'] or b['target'] in required)]
    fills = [b['target'] for b in build if b['target']]
    if len(required) != 18 or collections.Counter(fills) != collections.Counter(required):
        raise ValueError('BI contract changed: expected exactly 18 unique maintainable FILL targets')
    return dict(targets=targets, build=build, cleanup_targets=all_definitions['targets'],
                excluded_targets=[t for t in all_definitions['targets'] if not t['required']],
                bi13_end_date=end_date)


def select_history(source, destination, limit, warmup):
    """Keep a continuous prefix, preserving dependencies and transaction order."""
    count, previous, seen = 0, None, set()
    kinds = collections.Counter()
    with source.open() as src, destination.open('w') as dst:
        for line in src:
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event.get('operations'), list) or not event['operations']:
                raise ValueError('Every transaction must contain operations')
            if event['id'] in seen:
                raise ValueError('Duplicate transaction ID: ' + event['id'])
            sequence = event['sequence']
            if previous is not None and sequence <= previous:
                raise ValueError('History must have increasing sequence numbers')
            previous = sequence
            seen.add(event['id'])
            dst.write(json.dumps(event, ensure_ascii=False) + '\n')
            count += 1
            if count > warmup:
                kinds[event['kind']] += 1
            if limit and count >= warmup + limit:
                break
    if count <= warmup or (limit and count != warmup + limit):
        raise ValueError(f'History has {count} transactions; requested warmup={warmup}, measured={limit}')
    return dict(transaction_count=count, warmup=warmup, measured=count - warmup,
                measured_by_kind=dict(sorted(kinds.items())), history_sha256=sha256(destination))


def database_audit(source):
    files = {}
    for path in sorted(source.rglob('*')):
        if path.is_symlink():
            raise ValueError('Database source must not contain symlinks: ' + str(path))
        if path.is_file():
            stat = path.stat()
            files[str(path.relative_to(source))] = dict(size=stat.st_size, mtime_ns=stat.st_mtime_ns)
    hashes = {name: sha256(source / name) for name in
              ('schema', 'graph.yaml', 'catalog_indexes.shadow', 'catalog_indexes.shadow.building')
              if (source / name).is_file()}
    return dict(files=files, metadata_sha256=hashes)


def linked_libraries(binary, env=None):
    result = subprocess.run(['ldd', str(binary)], env=env, capture_output=True, text=True, check=True)
    libraries = {}
    for line in result.stdout.splitlines():
        match = re.match(r'\s*(\S+) => (/\S+) \(', line)
        if match:
            libraries[match[1]] = Path(match[2])
    if 'not found' in result.stdout:
        raise RuntimeError(result.stdout)
    return libraries, result.stdout


def freeze_runtime(binary, output):
    runtime = output / 'runtime'
    runtime.mkdir()
    libraries, original_ldd = linked_libraries(binary)
    if 'libneug.so' not in libraries:
        raise ValueError('Benchmark must dynamically link libneug.so')
    sources = {'benchmark_bi_transactions': binary, 'libneug.so': libraries['libneug.so']}
    for name, path in libraries.items():
        if name.startswith('libmimalloc.so'):
            sources[name] = path
    manifest = {}
    for name, path in sources.items():
        before = sha256(path)
        shutil.copy2(path, runtime / name)
        if before != sha256(runtime / name) or before != sha256(path):
            raise RuntimeError('Build changed while freezing ' + str(path))
        manifest[name] = dict(source=str(path), sha256=before)
    env = dict(os.environ)
    env['LD_LIBRARY_PATH'] = str(runtime) + (':' + env['LD_LIBRARY_PATH'] if env.get('LD_LIBRARY_PATH') else '')
    env.update(MIMALLOC_DECOMMIT_DELAY='0', MIMALLOC_SEGMENT_DECOMMIT_DELAY='0', MIMALLOC_PAGE_RESET='1',
               GLOG_minloglevel='1', GLOG_logtostderr='1', GLOG_v='0')
    actual, ldd = linked_libraries(runtime / 'benchmark_bi_transactions', env)
    if actual['libneug.so'].resolve() != (runtime / 'libneug.so').resolve():
        raise RuntimeError('Frozen benchmark did not resolve the frozen core library')
    (runtime / 'ldd-before.txt').write_text(original_ldd)
    (runtime / 'ldd.txt').write_text(ldd)
    write_json(runtime / 'manifest.json', manifest)
    write_json(runtime / 'environment.json', {key: env[key] for key in
               ('LD_LIBRARY_PATH', 'MIMALLOC_DECOMMIT_DELAY', 'MIMALLOC_SEGMENT_DECOMMIT_DELAY',
                'MIMALLOC_PAGE_RESET', 'GLOG_minloglevel', 'GLOG_logtostderr', 'GLOG_v')})
    return runtime, env


def execute(command, env, output, log_prefix=''):
    """Always reap the child before the caller removes its disposable database."""
    with (output / (log_prefix + 'stdout.log')).open('w') as stdout, (output / (log_prefix + 'engine.log')).open('w') as stderr:
        child = subprocess.Popen(command, env=env, stdout=stdout, stderr=stderr)
        try:
            while True:
                try:
                    return child.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    print(f'  running {output.name} (pid {child.pid}); events: {output / "events.jsonl"}', flush=True)
        except BaseException:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            raise


def timing_metrics(rows):
    if not rows:
        raise ValueError('No committed measurements')
    totals = {name: sum(row[name] for row in rows) for name in
              ('total_ns', 'maintenance_ns', 'pure_transaction_ns', 'commit_ns')}
    if any(row['total_ns'] != row['maintenance_ns'] + row['pure_transaction_ns'] or
           row['maintenance_ns'] < 0 or row['pure_transaction_ns'] < 0 for row in rows):
        raise ValueError('Invalid maintenance-time decomposition')
    count = len(rows)
    reciprocal = lambda value: NS * count / value if value > 0 else None
    return dict(transactions=count, **totals,
                mean_total_us=totals['total_ns'] / count / 1000,
                mean_maintenance_us=totals['maintenance_ns'] / count / 1000,
                mean_pure_transaction_us=totals['pure_transaction_ns'] / count / 1000,
                tps_total=reciprocal(totals['total_ns']),
                tps_pure_estimate=reciprocal(totals['pure_transaction_ns']))


def summarize_trial(report, config):
    events = [json.loads(line) for line in (report / 'events.jsonl').read_text().splitlines()]
    if not events or events[-1].get('event') != 'finished' or events[-1].get('status') != 'passed':
        raise RuntimeError('Benchmark failed; see ' + str(report / 'events.jsonl'))
    opens = [e for e in events if e['event'] == 'database_open']
    if len(opens) != 1:
        raise RuntimeError('Each trial must open the database exactly once')
    timings = [e for e in events if e['event'] == 'transaction_timing']
    expected = [json.loads(line)['id'] for line in (report / 'transactions.jsonl').read_text().splitlines()]
    if [e['id'] for e in timings] != expected or len(timings) != config['transaction_count']:
        raise RuntimeError('Incomplete transaction history')
    if any(e['status'] != 'committed' for e in timings):
        raise RuntimeError('Non-committed transaction in throughput data')
    for i, row in enumerate(timings):
        if row['phase'] != ('warmup' if i < config['warmup'] else 'measured'):
            raise RuntimeError('Incorrect warmup classification')
    if config['indexed']:
        registered = [e for e in events if e['event'] == 'registration']
        if {e['target'] for e in registered if e['status'] == 'active'} != {t['target'] for t in config['targets']}:
            raise RuntimeError('Not all 18 maintainers are active')
    elif any(e['maintenance_ns'] or e['maintenance_callbacks'] for e in timings):
        raise RuntimeError('Unindexed control includes maintenance')
    if any(e.get('status') in ('error', 'failed', 'oracle_error') for e in events):
        raise RuntimeError('Failure event in benchmark trial')
    measured = [e for e in timings if e['phase'] == 'measured']
    for row in timings:
        row['tps_total'] = NS / row['total_ns'] if row['total_ns'] else None
        row['tps_pure_estimate'] = NS / row['pure_transaction_ns'] if row['pure_transaction_ns'] else None
    fields = ['ordinal', 'id', 'kind', 'phase', 'operations', 'total_ns', 'maintenance_ns',
              'pure_transaction_ns', 'commit_ns', 'maintenance_callbacks', 'outermost_callbacks',
              'inclusive_edge_callback_ns', 'tps_total', 'tps_pure_estimate']
    with (report / 'transactions.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(timings)
    summary = dict(status='passed', database_open_count=1, indexed=config['indexed'],
                   measured=timing_metrics(measured), warmup_transactions=config['warmup'],
                   by_kind={kind: timing_metrics([e for e in measured if e['kind'] == kind])
                            for kind in sorted({e['kind'] for e in measured})})
    write_json(report / 'summary.json', summary)
    return measured, summary


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-db', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--transactions', type=Path, default=DEFAULT_HISTORY)
    parser.add_argument('--output', type=Path, default=DEFAULT_RUNS / ('bi_tp_benchmark_' + dt.datetime.now().strftime('%Y%m%dT%H%M%S')))
    parser.add_argument('--binary', type=Path, default=REPO / 'build/tests/transaction/benchmark_bi_transactions')
    parser.add_argument('--scratch-parent', type=Path, default=WORK / 'scratch')
    parser.add_argument('--limit', type=int, default=1000, help='Measured prefix length after warmup; 0 = all remaining history')
    parser.add_argument('--warmup', type=int, default=0, help='Commit first N transactions in both histories, excluding their timings from TPS')
    parser.add_argument('--repeats', type=int, default=1, help='Fresh copies each repeat; alternate which variant runs first')
    parser.add_argument('--memory-level', type=int, choices=(0, 1, 2), default=0)
    parser.add_argument('--end-date', default='2012-11-30', help='Fixed BI13 predicate parameter')
    parser.add_argument('--verify-indexes', action='store_true', help='Full baseline/final source queries outside timed spans')
    parser.add_argument('--verify-source', action='store_true', help='Check independent source model around each transaction, outside timing (warms data)')
    parser.add_argument('--prepare-only', action='store_true', help='Write input/definitions without copying or opening databases')
    parser.add_argument('--synthetic', action='store_true', help='Small 48-transaction fixture smoke test, not an SF10 performance result')
    args = parser.parse_args(argv)
    if args.limit < 0 or args.warmup < 0 or args.repeats < 1:
        parser.error('limit/warmup must be nonnegative; repeats must be positive')
    return args


def main(argv=None):
    args = arguments(argv)
    source = args.source_db.resolve()
    output = args.output.resolve()
    scratch_parent = args.scratch_parent.resolve()
    if output == source or source in output.parents or scratch_parent == source or source in scratch_parent.parents:
        raise ValueError('Reports and scratch copies must be outside the source database')
    if output.exists():
        raise ValueError('Output must be a new directory: ' + str(output))
    config = maintainable_definitions(args.end_date)
    config.update(memory_level=args.memory_level, verify_indexes=args.verify_indexes,
                  verify_source=args.verify_source, verify_each_transaction=args.synthetic)
    if not args.synthetic and (not source.is_dir() or not (source / 'schema').is_file()):
        raise ValueError('Source is not a database directory: ' + str(source))
    output.mkdir(parents=True)
    history = args.transactions.resolve()
    if history.is_dir():
        history /= 'transactions.jsonl'
    if args.synthetic:
        from prepare_bi_synthetic import fixture
        config['bootstrap'], transactions = fixture(3)
        history = output / 'synthetic-history.jsonl'
        history.write_text(''.join(json.dumps(t) + '\n' for t in transactions))
        config.update(verify_indexes=True, verify_source=True)
        if args.limit == 1000:
            args.limit = 0
    selection = select_history(history, output / 'transactions.jsonl', args.limit, args.warmup)
    config.update(selection)
    write_json(output / 'benchmark_input.json', config)
    write_json(output / 'experiment.json', dict(source_database=None if args.synthetic else str(source),
               input_history=str(history), fixture=args.synthetic, repeats=args.repeats,
               selection=selection, maintenance_contract='18 required targets from prepare_bi_index_samples.definitions',
               timing='acquire UpdateTransaction + operations + Commit + destruction; excludes open/build/oracle/JSON parsing/report I/O',
               maintenance_timing='union of synchronous TP callback wall spans; nested callbacks counted once',
               pure_time='total_ns - maintenance_ns; residual includes dispatch, WAL, and storage costs',
               throughput='1e9 * measured_commits / sum(measured_ns); serial service rate, no concurrent clients'))
    if args.prepare_only:
        print(f'Prepared {selection["measured"]} measured transactions and 18 indexes: {output}')
        return 0
    runtime, env = freeze_runtime(args.binary.resolve(), output)
    before = database_audit(source) if not args.synthetic else None
    write_json(output / 'source_before.json', before)
    scratch_parent.mkdir(parents=True, exist_ok=True)
    all_rows = {'indexed': [], 'unindexed': []}
    trials = []
    failure = None
    try:
        for repeat in range(args.repeats):
            variants = ('unindexed', 'indexed') if repeat % 2 == 0 else ('indexed', 'unindexed')
            for variant in variants:
                report = output / f'repeat-{repeat + 1:02d}-{variant}'
                report.mkdir()
                trial_config = dict(config, indexed=variant == 'indexed')
                write_json(report / 'benchmark_input.json', trial_config)
                shutil.copy2(output / 'transactions.jsonl', report / 'transactions.jsonl')
                scratch = Path(tempfile.mkdtemp(prefix='bi_tp_benchmark_', dir=scratch_parent))
                run = dict(database_copy=str(scratch), source_database=None if args.synthetic else str(source),
                           runtime=str(runtime), repeat=repeat + 1, variant=variant, cleanup_required=True)
                write_json(report / 'run.json', run)
                try:
                    print(f'{report.name}: copying/opening database, then replaying {selection["transaction_count"]} transactions', flush=True)
                    copy_start = time.monotonic()
                    if not args.synthetic:
                        copy_code = execute(['cp', '-a', '--reflink=auto', '--sparse=always',
                                             str(source) + '/.', str(scratch)], env, report, 'copy-')
                        if copy_code:
                            raise RuntimeError(f'Database copy exited {copy_code}; see copy-engine.log')
                    run['copy_seconds'] = time.monotonic() - copy_start
                    command = [str(runtime / 'benchmark_bi_transactions'), str(scratch), str(report)]
                    run['command'] = command
                    run['exit_code'] = execute(command, env, report)
                    if run['exit_code']:
                        raise RuntimeError(f'{report.name} exited {run["exit_code"]}; see engine.log/events.jsonl')
                    measured, summary = summarize_trial(report, trial_config)
                    all_rows[variant].extend(measured)
                    trials.append(dict(report=str(report), **summary))
                finally:
                    # scratch is an exact mkdtemp-owned path, never a user directory.
                    shutil.rmtree(scratch)
                    run.update(database_copy_deleted=not scratch.exists(), cleanup_required=False)
                    write_json(report / 'run.json', run)
                print(f'  {variant}: {summary["measured"]["tps_total"]:.2f} TPS; copy deleted', flush=True)
    except BaseException as exc:
        failure = exc
    finally:
        after = database_audit(source) if not args.synthetic else None
        unchanged = before == after if not args.synthetic else None
        write_json(output / 'source_audit.json', dict(applicable=not args.synthetic,
                   unchanged=unchanged, after=after))
        if unchanged is False and failure is None:
            failure = RuntimeError('Source database changed during experiment')
    if failure:
        write_json(output / 'summary.json', dict(status='failed', error=str(failure),
                   completed_trials=trials, source_unchanged=unchanged))
        raise failure
    combined = {variant: timing_metrics(rows) for variant, rows in all_rows.items()}
    summary = dict(status='passed', fixture=args.synthetic, repeats=args.repeats,
                   source_unchanged=unchanged, variants=combined, trials=trials,
                   by_kind={variant: {kind: timing_metrics([r for r in rows if r['kind'] == kind])
                            for kind in sorted({r['kind'] for r in rows})}
                            for variant, rows in all_rows.items()})
    write_json(output / 'summary.json', summary)
    rows = [dict(variant=variant, **metrics) for variant, metrics in combined.items()]
    with (output / 'comparison.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    lines = ['# BI TP transaction throughput', '',
             'Synthetic smoke test; not SF10 performance.' if args.synthetic else 'Database copy, serial UpdateTransaction replay.', '',
             '| Variant | N | Mean total (us) | Mean maintenance (us) | Mean residual (us) | Actual TPS | Residual TPS estimate |',
             '|---|---:|---:|---:|---:|---:|---:|']
    for row in rows:
        lines.append('| {variant} | {transactions} | {mean_total_us:.3f} | {mean_maintenance_us:.3f} | {mean_pure_transaction_us:.3f} | {tps_total:.2f} | {tps_pure_estimate:.2f} |'.format(**row))
    lines += ['', 'TPS = 1e9 * N / sum(ns). Warmup commits extend history but are excluded from N and elapsed sums.',
              'Residual = total - outermost maintainer callback wall time. It includes dispatch and WAL/storage costs; the real unindexed control is reported separately.',
              'Database open, copy, index construction, JSON parsing, report I/O and optional correctness queries are outside transaction timing.',
              'All disposable databases were deleted.',
              'Synthetic mode opened no source database; source audit is not applicable.' if args.synthetic else
              'Source size/mtime and metadata hashes matched the pre-run audit.']
    (output / 'REPORT.md').write_text('\n'.join(lines) + '\n')
    print('\n'.join(lines))
    print(f'Artifacts: {output}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
