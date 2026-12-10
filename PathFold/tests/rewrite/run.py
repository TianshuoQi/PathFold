#!/usr/bin/env python3
"""Current-checkout rewrite correctness and performance regression suite."""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import traceback

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[1]
WORK = os.environ.get('PATHFOLD_WORK_DIR')
CONFIG = json.loads((HERE / 'inputs/config.json').read_text())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def disk_path(path):
    """Resolve a run path; with PATHFOLD_WORK_DIR set, it must lie beneath it."""
    path = path.resolve()
    root = os.environ.get('PATHFOLD_WORK_DIR')
    if root and not path.is_relative_to(Path(root).expanduser().resolve()):
        raise ValueError(f'Experiment path must be under PATHFOLD_WORK_DIR={root}: {path}')
    return path


def input_path(args, value):
    """Config paths are relative to --docs, or to this suite for inputs/."""
    path = Path(value)
    if path.is_absolute():
        return path
    return HERE / path if path.parts[0] == 'inputs' else args.docs / path


def choose(workloads, queries=None, ids=None):
    cases = [c for c in CONFIG['cases'] if c['workload'] in workloads]
    if queries:
        requested = {q.lower() for q in queries}
        missing = requested - {c['query'].lower() for c in cases}
        if missing:
            raise ValueError(f'Unknown queries: {sorted(missing)}')
        cases = [c for c in cases if c['query'].lower() in requested]
    if ids:
        if set(ids) - {c['id'] for c in cases}:
            raise ValueError('Unknown case or case outside selected queries')
        cases = [c for c in cases if c['id'] in ids]
    if not cases:
        raise ValueError('Empty selection is not a passing test')
    return cases


def check_build_source(build):
    cache = build / 'CMakeCache.txt'
    if cache.exists():
        home = next((line.split('=', 1)[1] for line in cache.read_text().splitlines()
                     if line.startswith('CMAKE_HOME_DIRECTORY:')), None)
        if home is None or Path(home).resolve() != SOURCE:
            raise ValueError(f'Build cache belongs to another checkout: {home}')


def snapshot(build):
    tracked = subprocess.check_output(
        ['git', '-C', str(SOURCE), 'ls-files', '--cached', '--others',
         '--exclude-standard', '-z'], text=True).split('\0')
    files = [SOURCE / p for p in tracked if p and (SOURCE / p).is_file()]
    files += list(HERE.rglob('*.py')) + list((HERE / 'inputs').glob('*.json'))
    return dict(head=subprocess.check_output(
        ['git', '-C', str(SOURCE), 'rev-parse', 'HEAD'], text=True).strip(),
        sources={str(p.relative_to(SOURCE)): digest(p) for p in files},
        binaries={str(p): digest(p) for p in [build / 'src/libneug.so',
                  *sorted((build / 'tools/python_bind').glob('*.so'))]})


def command(argv, log, env, timeout):
    with log.open('w') as out:
        process = subprocess.Popen(list(map(str, argv)), cwd=SOURCE, env=env,
                                   stdout=out, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        try:
            code = process.wait(timeout=timeout)
        except BaseException:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise
    if code:
        raise RuntimeError(f'exit={code}: {log}')


def performance_failures(rows, policy):
    failures = []
    for row in rows:
        expected = policy['cases'][row['case_id']]
        if expected['deferred']:
            continue
        minimum = expected['speedup'] * policy['retained_speedup_fraction']
        if row['speedup'] < minimum:
            failures.append(f"{row['case_id']}: speedup {row['speedup']:.3f} < {minimum:.3f}")
        if expected['require_stable'] and not row['stable']:
            failures.append(f"{row['case_id']}: lost stable acceleration")
    return failures


def preflight(args, cases):
    check_build_source(args.build_dir)
    hashes = {}
    if any(c['query'] == 'BI13' for c in cases):
        parameter_index = json.loads((HERE / 'inputs/parameter-index.json').read_text())
        path = args.docs / 'NeuG/queries/index/ldbc-bi/bi13/parameter.cypher'
        if digest(path) != parameter_index['sha256']:
            raise ValueError(f'Parameter index definition changed: {path}')
        hashes[str(path)] = digest(path)
    for case in cases:
        for key, content in [('neug_source', 'neug_template'), ('neo4j_source', 'neo4j_query')]:
            path = input_path(args, case[key])
            if path.read_text() != case[content]:
                raise ValueError(f'Query changed; reference must be reviewed: {path}')
            hashes[str(path)] = digest(path)
    for workload in {c['workload'] for c in cases}:
        for entry in CONFIG['setup'][workload]:
            path = input_path(args, entry['path'])
            if path.read_text() != entry['sql']:
                raise ValueError(f'Index definition changed: {path}')
            hashes[str(path)] = digest(path)
    for name, expected in json.loads((HERE / 'inputs/helpers.json').read_text()).items():
        path = args.docs / 'NeuG/scripts/benchmark' / name
        if digest(path) != expected:
            raise ValueError(f'Query renderer changed: {path}')
        hashes[str(path)] = expected
    refs = json.loads((HERE / 'inputs/neo4j-reference-manifest.json').read_text())['files']
    for c in cases:
        name = c['id'] + '-neo4j.json'
        path = args.fixtures / 'references' / name
        if digest(path) != refs[name]:
            raise ValueError(f'Neo4j reference changed: {name}')
        hashes[str(path)] = refs[name]
    return hashes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workload', nargs='+', choices=['bi', 'lsqb', 'finbench', 'hetionet'],
                        default=['bi', 'lsqb', 'finbench', 'hetionet'])
    parser.add_argument('--query', nargs='+')
    parser.add_argument('--case', nargs='+')
    parser.add_argument('--correctness-only', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--build-dir', type=Path, default=SOURCE / 'build')
    parser.add_argument('--fixtures', type=Path, default=HERE / 'reference',
                        help='directory holding references/<case>-neo4j.json')
    parser.add_argument('--db-root', type=Path,
                        default=os.environ.get('PATHFOLD_REWRITE_DB_ROOT'),
                        help='index-free SF1 databases db, db-lsqb, db-finbench, db-hetionet '
                             '(default: $PATHFOLD_REWRITE_DB_ROOT); copied before use')
    parser.add_argument('--docs', type=Path, default=os.environ.get('PATHFOLD_EXPERIMENT_DOCS'),
                        help='experiment package checkout (default: $PATHFOLD_EXPERIMENT_DOCS)')
    parser.add_argument('--output-root', type=Path,
                        default=Path(WORK) / 'rewrite-regression' if WORK
                        else SOURCE / 'build/rewrite-regression')
    parser.add_argument('--cpu', type=int, default=min(os.sched_getaffinity(0)))
    parser.add_argument('--timeout', type=int, default=3600, help='seconds per build step/case phase')
    parser.add_argument('--jobs', type=int, default=16)
    args = parser.parse_args()
    if args.db_root is None or args.docs is None:
        parser.error('pass --db-root and --docs, or set PATHFOLD_REWRITE_DB_ROOT and PATHFOLD_EXPERIMENT_DOCS')
    if args.timeout <= 0 or args.jobs <= 0 or args.cpu not in os.sched_getaffinity(0):
        raise ValueError('Invalid timeout, jobs or CPU')
    args.build_dir = disk_path(args.build_dir)
    args.output_root = disk_path(args.output_root)
    args.fixtures = disk_path(args.fixtures)
    cases = choose(args.workload, args.query, args.case)
    inputs = preflight(args, cases)
    databases = {}
    for workload in dict.fromkeys(c['workload'] for c in cases):
        key = 'db' if workload == 'bi' else 'db-' + workload
        path = disk_path(args.db_root / key)
        if not (path / 'graph.yaml').is_file():
            raise ValueError(f'Not a database: {path}')
        # Never follow an internal database symlink when making a writable copy.
        if any(p.is_symlink() for p in path.rglob('*')):
            raise ValueError(f'Database contains internal symlinks: {path}')
        databases[key] = path
    print(f'Source: {SOURCE}\nBuild: {args.build_dir}\nCases: {len(cases)}', flush=True)
    if args.dry_run:
        print('\n'.join(c['id'] for c in cases))
        return 0
    args.output_root.mkdir(parents=True, exist_ok=True)
    # One regression run at a time per output root.
    with (args.output_root / '.run.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        name = datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
        run = disk_path(args.output_root / name)
        run.mkdir()
        for directory in ['tmp', 'cache', 'logs', 'results']:
            (run / directory).mkdir()
        env = dict(os.environ)
        for key in list(env):
            if key.startswith(('NEUG_', 'GLOG_')) or key in ['FINAL_WORKER', 'LD_PRELOAD', 'PYTHONHOME']:
                env.pop(key)
        env.update({k: str(run / 'tmp') for k in ['TMPDIR', 'TMP', 'TEMP']})
        env.update(PYTHONDONTWRITEBYTECODE='1', XDG_CACHE_HOME=str(run / 'cache'),
                   CCACHE_DIR=str(run / 'cache/ccache'), GLOG_log_dir=str(run / 'logs'),
                   PYTHONPATH=os.pathsep.join(map(str, [args.build_dir / 'tools/python_bind',
                       SOURCE / 'tools/python_bind', *filter(None, [os.environ.get('PYTHONPATH')])])),
                   LD_LIBRARY_PATH=os.pathsep.join(filter(None, [str(args.build_dir / 'src'), os.environ.get('LD_LIBRARY_PATH')])), DEBUG='ON', GLOG_v='1',
                   REWRITE_SOURCE=str(SOURCE), REWRITE_BUILD=str(args.build_dir),
                   REWRITE_RUN_ROOT=str(args.output_root), REWRITE_FIXTURES=str(args.fixtures),
                   REWRITE_DOCS=str(args.docs), VALIDATION_OUTPUT=str(run),
                   VALIDATION_CPU=str(args.cpu), VERSION=name)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        os.environ['REWRITE_FIXTURES'] = str(args.fixtures)
        print(f'Results: {run}', flush=True)
        try:
            command(['cmake', '-S', SOURCE, '-B', args.build_dir, '-DBUILD_PYTHON=ON',
                     f'-DPython_EXECUTABLE={sys.executable}'], run / 'logs/configure.log', env, args.timeout)
            check_build_source(args.build_dir)
            command(['cmake', '--build', args.build_dir, '--target', 'neug_py_bind',
                     '-j', args.jobs], run / 'logs/build.log', env, args.timeout)
            command([sys.executable, '-B', HERE / 'runtime_check.py'],
                    run / 'logs/runtime.log', env, args.timeout)
            state = snapshot(args.build_dir)
            (run / 'source.patch').write_bytes(subprocess.check_output(
                ['git', '-C', str(SOURCE), 'diff', 'HEAD']))
            (run / 'manifest.json').write_text(json.dumps(dict(build=state, inputs=inputs,
                cpu=args.cpu, cases=[c['id'] for c in cases], databases={k: str(v) for k, v in databases.items()},
                neo4j_rerun=False, environment={k: v for k, v in env.items()
                    if k.startswith(('REWRITE_', 'VALIDATION_', 'NEUG_', 'GLOG_'))
                    or k in ['PYTHONPATH', 'LD_LIBRARY_PATH', 'TMPDIR', 'VERSION']}), indent=2))
            for key, source in databases.items():
                command(['cp', '-a', '--reflink=auto', '--sparse=always', source, run / key],
                        run / 'logs' / (key + '-copy.log'), env, args.timeout)
            # The databases hold no indexes: build the experiment's NeuG indexes into the copies.
            for workload in dict.fromkeys(c['workload'] for c in cases):
                key = 'db' if workload == 'bi' else 'db-' + workload
                command([sys.executable, '-B', HERE / 'build_indexes.py', run / key, workload],
                        run / 'logs' / (key + '-indexes.log'), env, args.timeout)
            passed, failures = [], []
            for case in cases:
                try:
                    for mode in (['plans'] if args.correctness_only else ['plans', 'timing']):
                        print(f'{case["id"]}: {mode}', flush=True)
                        command([sys.executable, '-B', HERE / 'worker.py', case['id']],
                                run / 'logs' / (case['id'] + '-' + mode + '.log'),
                                dict(env, MODE=mode), args.timeout)
                    passed.append(case)
                except Exception as error:
                    detail = run / 'results' / (name + '-' + case['id'] + '-' + mode + '-failure.json')
                    failures.append(dict(case=case['id'], error=str(error),
                        detail=json.loads(detail.read_text()) if detail.exists() else None))
            if snapshot(args.build_dir) != state or preflight(args, cases) != inputs:
                raise RuntimeError('Sources, binaries or inputs changed during execution')
            from report import summarize
            performance = []
            if passed:
                summarize(run, name, passed, args.correctness_only)
                result = json.loads((run / 'summary.json').read_text())
                if not args.correctness_only:
                    performance = performance_failures(result['cases'], json.loads(
                        (HERE / 'inputs/performance.json').read_text()))
            else:
                result = dict(cases=[], queries=[])
            result.update(completed=not failures, selected_cases=len(cases), failures=failures,
                          performance_failures=performance,
                          passed=not failures and not performance, neo4j_rerun=False)
            (run / 'summary.json').write_text(json.dumps(result, indent=2, ensure_ascii=False))
            with (run / 'report.txt').open('a') as out:
                out.write(f'\nSelected={len(cases)}, verified={len(passed)}, failures={len(failures)}\n')
                out.write(json.dumps(dict(failures=failures, performance_failures=performance), ensure_ascii=False))
                out.write('\nPASS\n' if result['passed'] else '\nFAIL\n')
            return 2 if failures else 3 if performance else 0
        except BaseException:
            (run / 'failure.txt').write_text(traceback.format_exc())
            raise


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:
        print(f'FAIL: {error}', file=sys.stderr)
        sys.exit(2)
