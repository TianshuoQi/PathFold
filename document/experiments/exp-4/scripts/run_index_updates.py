#!/usr/bin/env python3
"""Reproduce Exp-4 index maintenance with one FILL per query session."""
from __future__ import annotations

import argparse
import collections
import copy
import csv
import dataclasses
import datetime
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import platform
from pathlib import Path
import re
import shutil
import signal
import statistics
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ROOT / 'experiments/exp-4/manifest.json'
from engine_build import engine_source
COMPONENTS = ('checkpoint', 'wal', 'schema', 'graph.yaml')
KEY = ('index', 'end_date', 'mutation', 'fill_target', 'percentage')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load(path):
    return json.loads(Path(path).read_text())


def sha(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024**2), b''):
            result.update(block)
    return result.hexdigest()


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)


def csv_rows(path):
    with Path(path).open(newline='') as stream:
        return list(csv.DictReader(stream))


def write_csv(path, rows):
    require(bool(rows), 'No results to write')
    with Path(path).open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def git(source, *args):
    return subprocess.check_output(['git', '-C', str(source), *args], text=True).strip()


def select_engine(config, manifest, revision=None):
    """Use the release pinned by the manifest without a Git checkout."""
    requested = revision if revision is not None else config.get('engine_commit')
    require(requested is None or requested == manifest['engine_commit'],
            'The selected Release build must match the manifest engine revision')
    require(not config.get('dependency_overrides'),
            'Use the dependencies bundled with the selected Release build')
    return manifest


def check_run_identity(record, manifest):
    # Older run records used the manifest's default engine and dependency pins.
    defaults = load(MANIFEST)
    recorded_commit = record.get('engine_commit', record.get('config', {}).get('engine_commit', defaults['engine_commit']))
    recorded_submodules = record.get('submodule_commits', defaults['submodule_commits'])
    require(recorded_commit == manifest['engine_commit'] and recorded_submodules == manifest['submodule_commits'],
            'Engine selection differs from execution; use the recorded --engine-commit')


def storage(path, config):
    base = Path(config['data_root']).resolve()
    if config.get('required_device'):
        device = subprocess.check_output(['findmnt', '-rn', '-T', str(base), '-o', 'SOURCE'], text=True).strip()
        require(device == config['required_device'], 'Data disk differs from the configured device')
    if config.get('required_mount'):
        mount = Path(config['required_mount'])
        require(base.stat().st_dev == mount.stat().st_dev, 'Data root differs from the configured mount')
    resolved = Path(path).resolve()
    require(resolved != base and resolved.is_relative_to(base), 'Output must be below data_root: ' + str(path))
    ancestor = resolved
    while not ancestor.exists():
        ancestor = ancestor.parent
    require(ancestor.stat().st_dev == base.stat().st_dev, 'Output crosses filesystem: ' + str(path))
    return resolved


def environment(root, config, release=None):
    temporary = storage(Path(root) / 'tmp', config)
    temporary.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith('NEUG_') and k not in ('LD_PRELOAD', 'LD_LIBRARY_PATH')}
    env.update(TMPDIR=str(temporary), TMP=str(temporary), TEMP=str(temporary),
               MPLCONFIGDIR=str(temporary / 'matplotlib'), XDG_CACHE_HOME=str(temporary / 'cache'),
               NEUG_DB_TMP_DIR=str(temporary), NEUG_EXTENSION_HOME_PYENV=str(temporary),
               GLOG_log_dir=str(temporary), PYTHONDONTWRITEBYTECODE='1', CI='OFF')
    if release:
        env['LD_LIBRARY_PATH'] = str(release)
    return env


def available_gib():
    return int(re.search(r'MemAvailable:\s+(\d+)', Path('/proc/meminfo').read_text())[1]) / 1048576


def clean_source(config, manifest):
    """Resolve the source recorded by the selected Release build and verify definitions."""
    source = engine_source(Path(config['build']), None)
    for query in manifest['queries']:
        require(sha(source / query['definition']) == query['definition_sha256'],
                'Index definition changed: ' + query['index'])
    require(sha(source / 'tests/inc/index/bi/bi13/parameter.cypher') ==
            manifest['bi13_parameter_sha256'], 'BI13 parameter definition changed')
    return source


def selected_tasks(manifest, workloads, indexes):
    known = {q['index'] for q in manifest['queries']} - manifest['aliases'].keys()
    require(not indexes or set(indexes) <= known, 'Use canonical query IDs listed by --plan')
    tasks = [t for t in manifest['tasks'] if (not workloads or t['workload'] in workloads) and (not indexes or t['index'] in indexes)]
    require(bool(tasks), 'Empty experiment selection')
    return tasks


def spec_name(query):
    """C++ index spec that runs a manifest query; differs from the query ID for BI4."""
    return query.get('spec', query['index'])


def executable(build, query, kind):
    if kind == 'verify' and query['workload'] == 'hetionet':
        return Path(build) / 'tests/inc/hetionet/verify_hetionet'
    if 'spec' in query:
        # Specs outside the Exp-1 catalog run through the multi-index BI drivers.
        return Path(build) / 'tests/inc' / query['workload'] / (kind + '_bi_all')
    directory = query['index'] if query['workload'] == 'bi' else query['directory']
    return Path(build) / 'tests/inc' / query['workload'] / directory / (kind + '_' + query['index'])


def binaries(config, manifest):
    build = Path(config['build'])
    paths = {p.name: p for q in manifest['queries'] for kind in ('bench', 'verify') for p in [executable(build, q, kind)]}
    paths.update({b['target']: build / 'tests/inc' / b['workload'] / b['target'] for b in manifest['boundaries']})
    paths['libneug.so'] = build / 'src/libneug.so'
    return paths


def snapshot(source):
    source = Path(source).resolve()
    files = {}
    for name in COMPONENTS:
        component = source / name
        require(component.exists(), 'Missing database component: ' + str(component))
        for path in [component, *component.rglob('*')] if component.is_dir() else [component]:
            require(not path.is_symlink(), 'Database components must be materialized, not symlinked: ' + str(path))
            if path.is_file():
                info = path.stat()
                files[str(path.relative_to(source))] = [info.st_size, info.st_mtime_ns]
    return dict(files=files, schema_sha256=sha(source / 'schema') if (source / 'schema').is_file() else None,
                graph_sha256=sha(source / 'graph.yaml'))


def check_inputs(config, tasks, performance_only=False):
    for workload in {t['workload'] for t in tasks}:
        for kind in (('benchmark',) if performance_only else ('validation', 'benchmark')):
            path = Path(config['databases'][workload][kind]).resolve()
            require(path.is_dir(), 'Database is missing: ' + str(path))
            snapshot(path)
    storage(config['build'], config)


def build_engine(config, manifest):
    source = clean_source(config, manifest)
    build = storage(config['build'], config)
    env = environment(build, config)
    configure = ['cmake', '-S', str(source), '-B', str(build), '-DCMAKE_BUILD_TYPE=Release',
                 '-DBUILD_EXAMPLES=ON', '-DBUILD_TEST=OFF', '-DBUILD_PYTHON=OFF', '-DBUILD_EXTENSIONS=OFF',
                 '-DENABLE_WERROR=OFF', '-DWITH_MIMALLOC=ON', '-DINC_INDEX_DEFINITION_ROOT=' + str(source / 'tests/inc/index')]
    configure += config.get('cmake_args', [])
    subprocess.run(configure, env=env, check=True)
    subprocess.run(['cmake', '--build', str(build), '--parallel', str(config['build_parallelism']), '--target', 'inc_index_tests'], env=env, check=True)
    paths = binaries(config, manifest)
    require(all(p.is_file() for p in paths.values()), 'Build did not produce all benchmark and validation targets')
    save(build / 'exp4-build.json', dict(engine_commit=manifest['engine_commit'], submodule_commits=manifest['submodule_commits'],
                                     engine_submodule_commits=manifest.get('engine_submodule_commits', manifest['submodule_commits']),
                                     dependency_overrides=manifest.get('dependency_overrides', {}),
                                     manifest_sha256=sha(MANIFEST),
                                     files={name: sha(path) for name, path in paths.items()}))


def check_build(config, manifest):
    proof = load(Path(config['build']) / 'exp4-build.json')
    require(proof['engine_commit'] == manifest['engine_commit'] and proof['manifest_sha256'] == sha(MANIFEST)
            and proof.get('submodule_commits', load(MANIFEST)['submodule_commits']) == manifest['submodule_commits'],
            'Run --build for this experiment manifest and engine selection')
    for name, path in binaries(config, manifest).items():
        require(path.is_file() and sha(path) == proof['files'][name], 'Built artifact changed: ' + str(path))


def freeze(config, manifest, output):
    check_build(config, manifest)
    release = output / 'release'
    release.mkdir()
    paths = binaries(config, manifest)
    dependencies = {}
    for path in paths.values():
        linkage = subprocess.check_output(['ldd', str(path)], text=True)
        require('not found' not in linkage, 'Unresolved runtime dependency: ' + str(path))
        for dependency in re.findall(r'=>\s+(/\S+)', linkage):
            resolved = Path(dependency).resolve()
            if not str(resolved).startswith(('/usr/', '/lib/')):
                name = Path(dependency).name
                require(name not in dependencies or sha(dependencies[name]) == sha(resolved), 'Conflicting runtime library names')
                dependencies[name] = resolved
    for name, path in {**dependencies, **paths}.items():
        shutil.copy2(path, release / name)
    frozen_env = environment(output, config, release)
    for name in paths:
        linkage = subprocess.check_output(['ldd', str(release / name)], env=frozen_env, text=True)
        require('not found' not in linkage, 'Frozen runtime dependency missing: ' + name)
        if name != 'libneug.so':
            match = re.search(r'libneug\.so\s+=>\s+(/\S+)', linkage)
            require(match and Path(match[1]).resolve() == (release / 'libneug.so').resolve(), 'Frozen executable uses another engine: ' + name)
    hashes = {p.name: sha(p) for p in release.iterdir() if p.is_file()}
    save(output / 'release.json', hashes)
    return release


def run_command(command, logfile, config, root, env):
    logfile = storage(logfile, config)
    logfile.parent.mkdir(parents=True, exist_ok=True)
    require(not logfile.exists(), 'Refusing to overwrite log: ' + str(logfile))
    started = time.monotonic()
    record = dict(command=list(map(str, command)), start=datetime.datetime.now().astimezone().isoformat())
    peak_rss_kib = 0
    with logfile.open('w') as stream:
        process = subprocess.Popen(record['command'], cwd=root, env=env, stdin=subprocess.DEVNULL,
                                   stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            while process.poll() is None:
                try:
                    status = Path(f'/proc/{process.pid}/status').read_text()
                    found = re.search(r'VmHWM:\s+(\d+)', status)
                    peak_rss_kib = max(peak_rss_kib, int(found[1]) if found else 0)
                except FileNotFoundError:
                    pass
                require(time.monotonic() - started < config['timeout_seconds'], 'Command timed out')
                require(available_gib() >= config['abort_below_available_memory_gib'], 'Low available memory; stopping this run')
                require(shutil.disk_usage(root).free >= 5 * 1024**3, 'Low data disk space; stopping this run')
                time.sleep(2)
        except BaseException:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            raise
    record.update(end=datetime.datetime.now().astimezone().isoformat(), exit_code=process.returncode,
                  elapsed_seconds=time.monotonic() - started, observed_peak_rss_kib=peak_rss_kib, log_sha256=sha(logfile))
    save(logfile.with_suffix('.execution.json'), record)
    require(process.returncode == 0, 'Command failed: ' + str(logfile))
    return logfile.read_text(errors='replace')


def copy_database(source, destination, config, root, directory):
    destination = storage(destination, config)
    require(not destination.exists(), 'Use a fresh database working copy')
    before = snapshot(source)
    inventory_file = root / 'input-snapshots.json'
    inventories = load(inventory_file) if inventory_file.exists() else {}
    source_key = str(Path(source).resolve())
    require(source_key not in inventories or inventories[source_key] == before, 'Source baseline changed between sessions')
    inventories[source_key] = before
    save(inventory_file, inventories)
    logical_bytes = sum(value[0] for value in before['files'].values())
    require(shutil.disk_usage(root).free > 1.2 * logical_bytes + 20 * 1024**3, 'Insufficient free data disk space')
    destination.mkdir(parents=True)
    run_command(['cp', '-a', '--no-preserve=ownership', '--sparse=always', '--reflink=auto',
                 *[str(Path(source) / n) for n in COMPONENTS], str(destination)],
                directory / 'copy.log', config, root, environment(root, config))
    for path in [destination, *destination.rglob('*')]:
        path.chmod(path.stat().st_mode | 0o200 | (0o100 if path.is_dir() else 0))
    require(before == snapshot(source), 'Source database changed during copy')
    require(before == snapshot(destination), 'Copy metadata/schema differ from source')
    save(directory / 'input.json', dict(source=str(Path(source).resolve()), metadata=before))
    return before


def remove_work(path, root, config):
    path = storage(path, config)
    require(path.is_relative_to(root / 'work') and path != root / 'work' and not path.is_symlink(), 'Unsafe working-copy cleanup')
    if path.exists():
        shutil.rmtree(path)


def parse_point(logfile, query, date, percentage, parser):
    text = Path(logfile).read_text()
    index = query['index']
    spec = spec_name(query)
    require(f'BENCHMARK_POINT_END index={spec} percentage={percentage} ok=1 base_restoration_checked=1' in text, 'Incomplete point: ' + str(logfile))
    require(not re.search(r'RESULT: FAIL|mismatches=[1-9]|equal=0|registered=0', text), 'Invalid measurement: ' + str(logfile))
    targets = {(g['name'], t) for g in query['groups'] for t in g['targets']}
    restored = re.findall(r'^ROUND_RESTORED group=(\S+) round=(\d+) equal=1$', text, re.M)
    expected_restored = {(g['name'], str(n)) for g in query['groups'] for n in range(1, 5)}
    require(len(restored) == len(expected_restored) and set(restored) == expected_restored, 'Incomplete round restoration')
    base = re.findall(r'^BASE_RESTORED (\S+) equal=1$', text, re.M)
    require(len(base) == len(query['groups']) and set(base) == {g['name'] for g in query['groups']}, 'Incomplete base restoration')
    samples, paths = {}, {}
    group, round_number = None, None
    for line in text.splitlines():
        match = re.match(r'\s*Mutation:\s*(\S+)', line)
        if match:
            group = match[1]
        match = re.match(r'\s*round (\d+)', line)
        if match:
            round_number = int(match[1])
        if line.startswith(('PATH ', 'MAINTENANCE ')):
            values = dict(re.findall(r'(\w+)=([^ ]+)', line))
            key = (values['mutation'], values['target'], round_number, values['operation'].lower())
            require(key not in paths and int(values['callbacks']) > 0, 'Missing or duplicate maintenance callback')
            paths[key] = float(values['callback_seconds']) + float(values.get('source_seconds', 0))
        match = re.match(r'\s*(\S+): FILL internal execution=([0-9.eE+-]+) s, DELETE maint=([0-9.eE+-]+) s .*?, INSERT maint=([0-9.eE+-]+) s', line)
        if match:
            key = (group, match[1], round_number)
            require(key not in samples, 'Duplicate round sample')
            samples[key] = tuple(map(float, match.groups()[1:]))
    require(len(samples) == 4 * len(targets) and len(paths) == 8 * len(targets), 'Missing measured rounds')
    prefixes = re.findall(r'SAMPLE_PREFIX group=(\S+) variant=(\d+) percentage=(\S+) population=(\d+) selected=(\d+) original_population=1', text)
    require(len(prefixes) == sum(len(g['variants']) for g in query['groups']), 'Missing physical-table samples')
    require({(g, int(v)) for g,v,_,_,_ in prefixes} == {(g['name'], v) for g in query['groups'] for v in range(len(g['variants']))}, 'Physical-table sample identities differ')
    for group_name, variant, pct, population, selected in prefixes:
        population = int(population)
        require(float(pct) == percentage and int(selected) == min(population, max(1, int(population * percentage / 100))), 'Incorrect event-edge denominator')
    parsed = [dataclasses.replace(r, end_date=date) if date and not r.end_date else r for r in parser.parse_log(Path(logfile), percentage)]
    require(all(r.index == spec for r in parsed), 'Result identity differs')
    parsed = [dataclasses.replace(r, index=index) for r in parsed]
    require(len(parsed) == len(targets) and {(r.mutation, r.fill_target) for r in parsed} == targets, 'Result target coverage differs')
    numeric = []
    for row in parsed:
        require(row.index == index and row.end_date == date and row.measured_rounds == 3, 'Result identity differs')
        fill = samples[(row.mutation, row.fill_target, 2)][0]
        require(fill > 0 and math.isfinite(fill), 'Invalid FILL baseline')
        print_bound = 0.5 * 10**(math.floor(math.log10(fill)) - 5) + 0.5e-6
        require(abs(fill - row.means['hot_fill_internal_execution']) <= print_bound + 1e-12, 'FILL summary differs from round data')
        require(row.standard_deviations['hot_fill_internal_execution'] == 0, 'FILL must have exactly one sample')
        for operation, offset in [('delete', 1), ('insert', 2)]:
            values = [samples[(row.mutation, row.fill_target, n)][offset] for n in (2, 3, 4)]
            tolerance = 1e-6 + max(values) * 1e-5
            require(abs(statistics.mean(values) - row.means[operation + '_maintenance']) <= tolerance, 'Measured mean differs')
            require(abs(statistics.stdev(values) - row.standard_deviations[operation + '_maintenance']) <= tolerance, 'Sample standard deviation differs')
            require(math.isclose(100 * statistics.mean(values) / fill, row.maintenance_to_hot_fill_internal_execution_percent[operation], rel_tol=2e-5, abs_tol=0.0002), 'Maintenance/FILL ratio differs')
            for n in range(1, 5):
                require(math.isclose(samples[(row.mutation, row.fill_target, n)][offset], paths[(row.mutation, row.fill_target, n, operation)], rel_tol=2e-5, abs_tol=1e-6), 'Deferred maintenance work excluded')
        for n in range(1, 5):
            values = samples[(row.mutation, row.fill_target, n)]
            require(values[0] == fill, 'FILL baseline changed within a session')
            numeric.append(dict(index=index, end_date=date, mutation=row.mutation, fill_target=row.fill_target,
                                percentage=percentage, round=n, warmup=n == 1, fill_seconds=values[0],
                                delete_maintenance_seconds=values[1], insert_maintenance_seconds=values[2]))
    return parsed, numeric


def parser_module(config):
    sys.path.insert(0, str(engine_source(Path(config['build']), None) / 'tests/inc/framework/scripts'))
    import run_benchmarks
    return run_benchmarks


def verify_session(output, task, manifest, config):
    query = next(q for q in manifest['queries'] if q['index'] == task['index'])
    tag = task['index'] + ('@' + task['end_date'] if task['end_date'] else '')
    directory = output / 'sessions' / tag
    console = directory / 'benchmark.log'
    execution = load(console.with_suffix('.execution.json'))
    require(execution['exit_code'] == 0 and execution['log_sha256'] == sha(console), 'Benchmark console changed')
    text = console.read_text()
    if task['end_date']:
        require('Definition parameter: endDate=' + task['end_date'] in text, 'BI13 date does not match its session')
    for marker in ('BENCHMARK_DB_OPEN ', 'BENCHMARK_DB_CLOSE ', 'BENCHMARK_INDEX_SETUP_BEGIN ', 'BENCHMARK_INDEX_SETUP_END '):
        require(text.count(marker) == 1, 'Expected one database session and one initial setup')
    require(f'threads={manifest["protocol"]["benchmark_threads"]}' in text.split('BENCHMARK_DB_OPEN ', 1)[1].splitlines()[0],
            'Benchmark thread count differs from manifest')
    require(f'BENCHMARK_DB_CLOSE index={spec_name(query)} closes=1 ok=1' in text, 'Database session failed')
    validation = load(directory / 'validation.json')
    performance_only = load(output / 'run.json').get('performance_only', False)
    if performance_only:
        require(validation == dict(passed=False, status='skipped', reason='performance-only requested'),
                'Performance-only run must explicitly record skipped correctness validation')
    else:
        require(validation['passed'] and validation['log_sha256'] == sha(directory / 'validation.log'), 'Correctness evidence missing or changed')
    parsed, numeric, raw_hashes, baseline = [], [], {}, {}
    parser = parser_module(config)
    for percentage in manifest['protocol']['percentages']:
        log = directory / 'raw' / str(percentage) / f'{spec_name(query)}_{percentage}pct.log'
        point, numbers = parse_point(log, query, task['end_date'], percentage, parser)
        raw_hashes[str(log.relative_to(directory))] = sha(log)
        for row in numbers:
            require(baseline.setdefault(row['fill_target'], row['fill_seconds']) == row['fill_seconds'], 'FILL changed between percentages')
        parsed.extend(point)
        numeric.extend(numbers)
    require(len(parsed) == task['expected_rows'], 'Incorrect result row count')
    proof = dict(passed=not performance_only, rows=len(parsed), raw_hashes=raw_hashes,
                 validation_log_sha256=validation.get('log_sha256'), console_sha256=sha(console))
    if performance_only:
        proof.update(performance_verified=True, correctness_validated=False)
    return parsed, numeric, proof


def verify_run(output, config, manifest):
    record = load(output / 'run.json')
    require(record['manifest_sha256'] == sha(MANIFEST), 'Manifest changed since execution')
    check_run_identity(record, manifest)
    clean_source(config, manifest)
    tasks = record['tasks']
    performance_only = record.get('performance_only', False)
    all_results, measurements, evidence = [], [], {}
    for task in tasks:
        parsed, numbers, proof = verify_session(output, task, manifest, config)
        tag = task['index'] + ('@' + task['end_date'] if task['end_date'] else '')
        saved = load(output / 'sessions' / tag / 'verified.json')
        require(proof == saved, 'Previously verified evidence changed: ' + tag)
        all_results.extend(parsed)
        measurements.extend(numbers)
        evidence[tag] = proof
    summary = []
    for row in all_results:
        value = dict(index=row.index, end_date=row.end_date, mutation=row.mutation, fill_target=row.fill_target, percentage=row.percentage, events=row.events, measured_rounds=row.measured_rounds, log_file=str(row.log_file))
        for metric in ('hot_fill_internal_execution', 'delete_maintenance', 'insert_maintenance'):
            value[metric + '_seconds'] = row.means[metric]
            value[metric + '_sd_seconds'] = row.standard_deviations[metric]
        for operation in ('delete', 'insert'):
            value[operation + '_maintenance_to_hot_fill_internal_execution_percent'] = row.maintenance_to_hot_fill_internal_execution_percent[operation]
        summary.append(value)
    require(len({tuple(row[k] for k in KEY) for row in summary}) == len(summary), 'Duplicate result identity')
    write_csv(output / 'benchmark_results.csv', summary)
    write_csv(output / 'measurements.csv', measurements)
    for name, digest in load(output / 'release.json').items():
        require(sha(output / 'release' / name) == digest, 'Frozen executable changed: ' + name)
    for check in ([] if performance_only else manifest['boundaries']):
        p = output / 'boundaries' / (check['target'] + '.log')
        proof = load(p.with_suffix('.execution.json'))
        require(proof['exit_code'] == 0 and proof['log_sha256'] == sha(p), 'Boundary evidence differs')
    ratios = []
    for r in all_results:
        for operation in ('delete', 'insert'):
            value = r.maintenance_to_hot_fill_internal_execution_percent[operation]
            if value > 10:
                ratios.append(dict(index=r.index, end_date=r.end_date, mutation=r.mutation, fill_target=r.fill_target,
                                   percentage=r.percentage, operation=operation, ratio_percent=value))
    full = tasks == manifest['tasks'] and not performance_only
    restoration_checks = 16 * sum(len(next(q for q in manifest['queries'] if q['index']==t['index'])['groups']) for t in tasks)
    input_fingerprints = {}
    for source, metadata in load(output/'input-snapshots.json').items():
        input_fingerprints[source] = dict(metadata_snapshot_sha256=hashlib.sha256(json.dumps(metadata,sort_keys=True).encode()).hexdigest(),schema_sha256=metadata['schema_sha256'],graph_sha256=metadata['graph_sha256'],files=len(metadata['files']),logical_bytes=sum(v[0] for v in metadata['files'].values()))
    result = dict(validated=not performance_only,performance_verified=True,performance_only=performance_only,
                  full_paper_complete=full,sessions=len(tasks),rows=len(all_results),operation_points=2*len(all_results),
                  measured_round_rows=len(measurements),correctness_sessions=0 if performance_only else len(tasks),
                  boundary_checks=0 if performance_only else len(manifest['boundaries']),round_restoration_checks=restoration_checks,
                  expected_full_scope=manifest['expected'],protocol=manifest['protocol'],engine_commit=manifest['engine_commit'],
                  runner_sha256=record.get('runner_sha256'),
                  submodule_commits=manifest['submodule_commits'],engine_sha256=load(output/'release.json')['libneug.so'],
                  engine_submodule_commits=manifest.get('engine_submodule_commits', manifest['submodule_commits']),
                  dependency_overrides=manifest.get('dependency_overrides', {}),
                  evidence=evidence,performance_reference=dict(threshold_percent=10,all_below_threshold=not ratios,exceeding_points=ratios),
                  source_databases=config['databases'],input_fingerprints=input_fingerprints,files_sha256={p.name:sha(p) for p in [output/'benchmark_results.csv',output/'measurements.csv']})
    save(output / 'verification.json', result)
    return result


def run_experiment(output, config, manifest, tasks, performance_only=False):
    source = clean_source(config, manifest)
    check_inputs(config, tasks, performance_only)
    check_build(config, manifest)
    require(not output.exists(), 'Output exists; use a fresh run directory')
    output.mkdir(parents=True)
    (Path(config['data_root']) / 'benchmark-work').mkdir(exist_ok=True)
    lock = (Path(config['data_root']) / 'benchmark-work/.exp4.lock').open('a+')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    save(output / 'run.json', dict(manifest_sha256=sha(MANIFEST),tasks=tasks,config=config,
                                   runner_sha256=sha(Path(__file__)),
                                   performance_only=performance_only,
                                   engine_commit=manifest['engine_commit'],submodule_commits=manifest['submodule_commits'],
                                   engine_submodule_commits=manifest.get('engine_submodule_commits', manifest['submodule_commits']),
                                   dependency_overrides=manifest.get('dependency_overrides', {}),
                                   host=dict(platform=platform.platform(),python=sys.version,cpu_count=os.cpu_count(),
                                             cpuinfo=Path('/proc/cpuinfo').read_text().split('\n\n')[0],
                                             meminfo=Path('/proc/meminfo').read_text())))
    try:
        release = freeze(config, manifest, output)
        env = environment(output, config, release)
        for boundary in ([] if performance_only else manifest['boundaries']):
            path = output / 'work/boundaries' / boundary['target']
            path.parent.mkdir(parents=True, exist_ok=True)
            command = [release / boundary['target']]
            if boundary['target'] != 'verify_key_membership':
                command.append(path)
            text = run_command(command, output / 'boundaries' / (boundary['target'] + '.log'), config, output, env)
            if boundary['pass_marker']:
                require(boundary['pass_marker'] in text, 'Boundary check did not pass')
            remove_work(path, output, config)
        for task in tasks:
            require(available_gib() >= config['min_available_memory_gib'], 'Insufficient available memory before session')
            clean_source(config, manifest)
            for name,digest in load(output/'release.json').items():
                require(sha(release/name)==digest, 'Frozen executable changed')
            query = next(q for q in manifest['queries'] if q['index'] == task['index'])
            tag = task['index'] + ('@' + task['end_date'] if task['end_date'] else '')
            directory = output / 'sessions' / tag
            directory.mkdir(parents=True)
            task_env = dict(env)
            if task['end_date']:
                task_env['NEUG_BI13_END_DATE'] = task['end_date']
            databases = config['databases'][task['workload']]
            if performance_only:
                save(directory/'validation.json',dict(passed=False,status='skipped',reason='performance-only requested'))
            else:
                validation_db = output / 'work/validation' / tag
                try:
                    before = copy_database(databases['validation'], validation_db, config, output, directory / 'validation-input')
                    command = [release / executable(config['build'], query, 'verify').name]
                    if task['workload'] == 'hetionet' or 'spec' in query:
                        command.append(spec_name(query))
                    command += [validation_db, '15']
                    text = run_command(command, directory/'validation.log', config, output, task_env)
                    groups = len(query['groups'])
                    require(f'Correctness summary for {spec_name(query)}: {groups}/{groups} mutation groups passed' in text and
                            not re.search(r'RESULT: FAIL|mismatches=[1-9]|equal=0', text), 'Query correctness failed')
                    require(snapshot(databases['validation']) == before, 'Validation source changed')
                    save(directory/'validation.json',dict(passed=True,log_sha256=sha(directory/'validation.log'),groups=groups,scale=databases['validation_scale']))
                finally:
                    remove_work(validation_db, output, config)
            benchmark_db = output / 'work/benchmark' / tag
            try:
                before = copy_database(databases['benchmark'], benchmark_db, config, output, directory/'benchmark-input')
                task_env.update(NEUG_INC_SESSION='1',NEUG_INC_SKIP_CORRECTNESS='1',
                                NEUG_INC_BENCHMARK_THREADS=str(manifest['protocol']['benchmark_threads']))
                save(output/'status.json',dict(stage='benchmarking',session=tag))
                command=[release/executable(config['build'],query,'bench').name, *([spec_name(query)] if 'spec' in query else []),
                         benchmark_db, '1,5,10,15', '4', directory/'raw']
                run_command(command,directory/'benchmark.log',config,output,task_env)
                require(snapshot(databases['benchmark'])==before,'Benchmark source changed')
                _,_,proof=verify_session(output,task,manifest,config)
                save(directory/'verified.json',proof)
            finally:
                remove_work(benchmark_db,output,config)
            print(('Performance verified (correctness skipped) ' if performance_only else 'Verified ')+tag,flush=True)
        result=verify_run(output,config,manifest)
        save(output/'status.json',dict(stage='complete',sessions=result['sessions'],rows=result['rows'],
                                      performance_only=performance_only,full_paper_complete=result['full_paper_complete']))
    except BaseException as error:
        save(output/'status.json',dict(stage='failed',error=str(error)))
        raise
    finally:
        lock.close()


def publish(output, destination, config, manifest, clean):
    result=verify_run(output,config,manifest)
    require(result['full_paper_complete'],'A subset or performance-only run cannot be published as the full paper experiment')
    require(not destination.exists() and not destination.is_relative_to(output) and not output.is_relative_to(destination),'Use a separate new final directory')
    destination.mkdir(parents=True)
    rows=[{k:v for k,v in row.items() if k!='log_file'} for row in csv_rows(output/'benchmark_results.csv')]
    write_csv(destination/'benchmark_results.csv',rows)
    shutil.copy2(output/'measurements.csv',destination/'measurements.csv')
    result['files_sha256']={p.name:sha(p) for p in [destination/'benchmark_results.csv',destination/'measurements.csv']}
    save(destination/'verification.json',result)
    (destination/'README.md').write_text('# Exp-4 final results\n\n51 sessions, 560 result rows, 1,120 DELETE/INSERT measurement points. Update ratios are 1%, 5%, 10% and 15%; each point has one warm-up round and three measured rounds.\n\n[Summary table](benchmark_results.csv), [per-round values](measurements.csv), [verification](verification.json).\n\nPoints above the 10% reference line are fully recorded in the verification file.\n')
    for name,digest in result['files_sha256'].items():
        require(sha(destination/name)==digest,'Published file hash differs')
    if clean:
        require((output/'run.json').is_file() and storage(output,config)==output,'Unsafe run cleanup')
        shutil.rmtree(output)


def main():
    ap=argparse.ArgumentParser(__doc__)
    ap.add_argument('--config',type=Path,required=True)
    ap.add_argument('--engine-commit',help='develop commit SHA to use; overrides config.engine_commit and the manifest default')
    mode=ap.add_mutually_exclusive_group(required=True)
    for name in ('plan','check-inputs','build','check','run','verify','publish'):
        mode.add_argument('--'+name,action='store_true')
    ap.add_argument('--workloads',nargs='+',choices=['bi','ic','lsqb','finbench','hetionet'])
    ap.add_argument('--queries',nargs='+')
    ap.add_argument('--performance-only',action='store_true',help='Skip boundary and query correctness tests; record performance without correctness certification')
    ap.add_argument('--output',type=Path)
    ap.add_argument('--destination',type=Path)
    ap.add_argument('--clean',action='store_true',help='Delete this verified work directory only after publication succeeds')
    args=ap.parse_args();config=load(args.config);manifest=select_engine(config,load(MANIFEST),args.engine_commit)
    require(not args.clean or args.publish, '--clean is only valid with --publish')
    require(not args.destination or args.publish, '--destination is only valid with --publish')
    require(not ((args.verify or args.publish) and (args.workloads or args.queries)), 'Verification uses the original run selection; omit query filters')
    require(not args.performance_only or (args.plan or args.check_inputs or args.check or args.run),
            '--performance-only applies to plan/check-inputs/check/run; verification uses the recorded mode')
    require(manifest['protocol']['percentages']==[1,5,10,15] and manifest['protocol']['rounds'] in (4, 6),'Unexpected experiment protocol')
    tasks=selected_tasks(manifest,args.workloads,args.queries)
    if args.plan:
        clean_source(config,manifest)
        print(json.dumps(dict(engine_commit=manifest['engine_commit'],submodule_commits=manifest['submodule_commits'],
                              engine_submodule_commits=manifest.get('engine_submodule_commits', manifest['submodule_commits']),
                              dependency_overrides=manifest.get('dependency_overrides', {}),
                              percentages=[1,5,10,15],performance_only=args.performance_only,
                              sessions=len(tasks),rows=sum(t['expected_rows'] for t in tasks),tasks=tasks),ensure_ascii=False,indent=2));return
    if args.check_inputs:
        clean_source(config,manifest);check_inputs(config,tasks,args.performance_only);print('Input and storage checks passed');return
    if args.build:
        build_engine(config,manifest);print('Build recorded');return
    if args.check:
        clean_source(config,manifest);check_inputs(config,tasks,args.performance_only);check_build(config,manifest);print('Source, data, storage and build checks passed');return
    require(args.output is not None,'--output is required')
    output=storage(args.output,config)
    if args.run:
        new_output = not output.exists()
        try:
            run_experiment(output,config,manifest,tasks,args.performance_only)
        except BaseException as error:
            if new_output and (output/'run.json').is_file():
                save(output/'status.json',dict(stage='failed',error=str(error)))
            raise
    elif args.verify:
        result=verify_run(output,config,manifest)
        print(json.dumps({k:result[k] for k in ['validated','performance_verified','performance_only','full_paper_complete','sessions','rows','operation_points']},indent=2))
    else:
        require(args.destination is not None,'--destination is required')
        publish(output,storage(args.destination,config),config,manifest,args.clean)
        print('Published '+str(args.destination))


if __name__=='__main__':
    try:
        main()
    except (ValueError,OSError,subprocess.SubprocessError) as error:
        print('ERROR: '+str(error),file=sys.stderr)
        sys.exit(1)
