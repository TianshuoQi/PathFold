#!/usr/bin/env python3
"""Measure native G-View queries against a raw Neo4j store."""
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
from datetime import timedelta
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
QUERY_ROOT = ROOT / 'G-View/queries'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def tpch_queries(parameters: Path, wanted):
    """Exp-1 TPC-H pairs: the 15 queries, cases from experiment-benchmark.csv in file order."""
    groups = {}
    with parameters.open(newline='') as handle:
        for row in csv.DictReader(handle, delimiter='|'):
            groups.setdefault(row['query'], []).append(json.loads(row['parameters']))
    out = []
    for q in (2, 3, 4, 5, 7, 8, 10, 11, 12, 13, 14, 15, 18, 19, 20):
        name = f'Q{q}'
        if wanted and name not in wanted:
            continue
        out.append({'query': name, 'file': f'q{q}.cypher',
                    'baseline': f'Neo4j/queries/baseline/tpch/q{q}.cypher',
                    'cases': [{'bindings': p, 'raw': p} for p in groups[f'tpch-{q}']]})
    return out


def manifest_queries(manifest: Path, workload, wanted):
    data = json.loads(manifest.read_text())
    out = []
    for q in data['queries']:
        if q['workload'] != workload or 'neo4j' not in q['engines']:
            continue
        if wanted and q['query'] not in wanted:
            continue
        e = q['engines']['neo4j']
        out.append({'query': q['query'], 'file': Path(e['optimized']['path']).name,
                    'baseline': e['baseline']['path'], 'cases': e['cases']})
    # The shared Exp1 manifest ends at Q7. The native LSQB catalog also ships Q8.
    if (workload == 'lsqb' and manifest.resolve() == ROOT / 'experiments/exp-1/manifest.json'
            and (not wanted or 'Q8' in wanted) and not any(q['query'] == 'Q8' for q in out)):
        out.append({'query': 'Q8', 'file': 'q8.cypher', 'baseline': 'Neo4j/queries/baseline/lsqb/q8.cypher',
                    'cases': [{'bindings': {}, 'raw': {}}]})
    return out


def write_conf(out: Path, database: Path, neo4j_home: Path, plugin_dir: Path, port, heap, pagecache, tx):
    plugins = out / 'plugins'
    plugins.mkdir(parents=True, exist_ok=True)
    # APOC core ships in the Neo4j labs folder; GDS comes from the shared plugin folder (as BI).
    for jar in [*neo4j_home.glob('labs/apoc-*-core.jar'), *plugin_dir.glob('*.jar')]:
        shutil.copy2(jar, plugins / jar.name)
    conf = out / 'conf'
    conf.mkdir(exist_ok=True)
    (conf / 'neo4j.conf').write_text('\n'.join([
        f'server.directories.data={database}/data', f'server.directories.logs={out}/logs',
        f'server.directories.run={out}/run', f'server.directories.plugins={plugins}',
        f'server.memory.heap.initial_size={heap}', f'server.memory.heap.max_size={heap}',
        f'server.memory.pagecache.size={pagecache}', f'dbms.memory.transaction.total.max={tx}',
        'db.tx_log.rotation.retention_policy=1 files', 'db.checkpoint.interval.time=10s',
        'server.jvm.additional=--add-opens=java.base/java.nio=ALL-UNNAMED',
        'server.default_listen_address=127.0.0.1', f'server.bolt.listen_address=127.0.0.1:{port}',
        'server.http.enabled=false', 'dbms.security.auth_enabled=false',
        'dbms.security.procedures.allowlist=apoc.*,gds.*,gview.*',
        'dbms.security.procedures.unrestricted=apoc.*,gds.*,gview.*',
        'db.filewatcher.enabled=false', 'initial.dbms.default_database=neo4j',
        'server.bolt.enabled=true', '']))
    return conf / 'neo4j.conf', plugins


def refresh_view(definition, case, ft, output, workload):
    bindings = case['bindings']
    if workload == 'bi':
        values = ft.decode_parameters(bindings)
        for key, days in (('date', 100), ('date', 200), ('dateA', 1), ('dateB', 1)):
            if key in values:
                suffix = 'day' if days == 1 else 'days'
                values[f'{key}_plus_{days}_{suffix}'] = values[key] + timedelta(days=days)

        def render(template):
            def literal(match):
                value = values[match[1]]
                return json.dumps(value.isoformat() if hasattr(value, 'isoformat') else value)
            return re.sub(r'\{\{(\w+)\}\}', literal, template)
    else:
        def render(template):
            return re.sub(r'\{(\w+)\}', lambda m: str(bindings[m[1]]), template)

    refresh = {'name': definition['name'], 'kind': definition['kind'], 'source_audit_deferred': True}
    text = render(definition['template'])
    if definition['kind'] == 'table':
        refresh['query'] = text
    else:
        spec = dict(definition['spec'])
        for key in ('partition_query', 'audit_query'):
            spec[key] = render(spec[key])
        refresh.update(create=text, spec=spec, key_column=0, output=str(output / definition['name']))
    return refresh


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--workload', required=True, choices=['bi', 'lsqb', 'finbench', 'hetionet', 'tpch'])
    p.add_argument('--database', type=Path, help='copy of the raw Neo4j store (holds data/)')
    p.add_argument('--build', type=Path)
    p.add_argument('--output', type=Path)
    p.add_argument('--manifest', type=Path, default=ROOT / 'experiments/exp-1/manifest.json',
                   help='manifest whose Neo4j cases to use (LSQB, FinBench, Hetionet)')
    p.add_argument('--tpch-parameters', type=Path, default=ROOT / 'parameters/tpch-sf10/experiment-benchmark.csv')
    p.add_argument('--queries', default='')
    p.add_argument('--groups', default='all', help="'all', 'default' (first) or a count")
    p.add_argument('--reps', type=int, default=3)
    p.add_argument('--check-baseline', action='store_true')
    p.add_argument('--port', type=int, default=18878)
    p.add_argument('--workers', type=int, default=4)
    p.add_argument('--heap', default='40G')
    p.add_argument('--pagecache', default='32G')
    p.add_argument('--tx-memory', default='36G')
    p.add_argument('--neo4j-home', type=Path)
    p.add_argument('--java-home', type=Path)
    p.add_argument('--plugin-dir', type=Path)
    p.add_argument('--plan', action='store_true', help='validate queries, catalogs and cases without a database')
    a = p.parse_args()

    ft = load('ft_rqs', ROOT / 'experiments/_shared/scripts/benchmark/run_query_speedup.py')

    directory = 'ldbc-bi' if a.workload == 'bi' else a.workload
    catalog = json.loads((QUERY_ROOT / 'index' / directory / 'views.json').read_text())
    wanted = set(filter(None, a.queries.split(',')))
    queries = (tpch_queries(a.tpch_parameters, wanted) if a.workload == 'tpch'
               else manifest_queries(a.manifest, a.workload, wanted))
    if not queries or wanted - {q['query'] for q in queries}:
        p.error('unknown or empty query selection')
    if a.reps < 1 or (a.groups not in ('default', 'all') and
                      (not a.groups.isdecimal() or int(a.groups) < 1)):
        p.error('groups and repetitions must be positive')
    for q in queries:
        (QUERY_ROOT / 'optimized' / directory / q['file']).read_text()
        (ROOT / q['baseline']).read_text()
        names = set(catalog['views']) | {d['name'] for d in catalog.get('dynamic', {}).get(q['query'], [])}
        if not q['cases'] or set(catalog['query_views'][q['query']]) - names:
            p.error(f"Incomplete catalog or cases for {q['query']}")
        for case in q['cases']:
            for definition in catalog.get('dynamic', {}).get(q['query'], []):
                refresh_view(definition, case, ft, Path('.'), a.workload)
    if a.plan:
        print(f"{a.workload}: {len(queries)} queries, {sum(len(q['cases']) for q in queries)} parameter groups")
        return
    for option in ('output', 'database', 'build', 'neo4j_home', 'java_home', 'plugin_dir'):
        if getattr(a, option) is None:
            p.error('--' + option.replace('_', '-') + ' is required to run')
    from neo4j import GraphDatabase
    out = a.output.resolve()
    if out.exists() and any(out.iterdir()):
        p.error('use a new or empty output directory')
    out.mkdir(parents=True, exist_ok=True)
    database = a.database.resolve()

    needed = {v for q in queries for v in catalog['query_views'][q['query']]}
    needed.update(v for q in queries for v in catalog.get('dependencies', {}).get(q['query'], []))
    dynamic = catalog.get('dynamic', {})
    dynamic_names = {d['name'] for q in queries for d in dynamic.get(q['query'], [])}
    spec = {'output': str(out), 'workers': a.workers, 'raw_checks': catalog.get('raw_checks', []),
            'creates': [], 'views': {}, 'table_views': {}}
    spec['lookup_indexes'] = {k: v for k, v in catalog.get('lookup_indexes', {}).items() if k in needed}
    for name, view in catalog['views'].items():
        if name not in needed or name in dynamic_names:
            continue
        if view['kind'] == 'record':
            spec['creates'].append(view['create'])
            spec['views'][name] = view['spec']
        else:
            spec['table_views'][name] = view['query']
    (out / 'spec.json').write_text(json.dumps(spec, indent=2) + '\n')

    conf, plugins = write_conf(out, database, a.neo4j_home, a.plugin_dir, a.port, a.heap, a.pagecache, a.tx_memory)
    cp = os.pathsep.join([str(a.build / 'classes'), str(a.neo4j_home / 'lib/*'), str(plugins / '*')])
    (out / 'run.json').write_text(json.dumps({
        'workload': a.workload, 'checkout': str(ROOT), 'database': str(database), 'build': str(a.build),
        'queries': [q['query'] for q in queries], 'groups': a.groups, 'reps': a.reps,
        'check_baseline': a.check_baseline, 'memory': [a.heap, a.pagecache, a.tx_memory],
        'manifest': str(a.manifest), 'tpch_parameters': str(a.tpch_parameters),
        'started': time.strftime('%Y-%m-%dT%H:%M:%S')}, indent=2) + '\n')
    samples = (out / 'samples.jsonl').open('a')
    setup_log = (out / 'setup.jsonl').open('a')

    def emit(handle, item):
        handle.write(json.dumps(ft.safe(item)) + '\n'); handle.flush()
        print(json.dumps({k: v for k, v in ft.safe(item).items() if k not in ('rows', 'baseline_rows')})[:300], flush=True)

    for marker in ('READY', 'STOP', 'DONE'):
        (out / marker).unlink(missing_ok=True)
    log = (out / 'server.log').open('w')
    started = time.perf_counter()
    process = subprocess.Popen([str(a.java_home / 'bin/java'), '-Xms' + a.heap, '-Xmx' + a.heap,
                                '--add-opens=java.base/java.nio=ALL-UNNAMED',
                                '--add-opens=java.base/java.lang=ALL-UNNAMED',
                                '-Dpathfold.database=' + str(database), '-Dpathfold.conf=' + str(conf), '-cp', cp,
                                'main.GViewWorkloadMain', str(out / 'spec.json')],
                               stdout=log, stderr=subprocess.STDOUT)
    failures = []
    try:
        while not (out / 'READY').exists():
            if process.poll() is not None:
                raise RuntimeError('G-View build failed; see ' + str(out / 'server.log'))
            time.sleep(2)
        emit(setup_log, {'kind': 'static-build', 'seconds': time.perf_counter() - started,
                         'preparation': json.loads((out / 'preparation.json').read_text())})
        with GraphDatabase.driver(f'bolt://127.0.0.1:{a.port}', auth=None,
                                  notifications_min_severity='OFF') as driver, \
                driver.session(database='neo4j') as session:
            def native(body, params, views):
                start = time.perf_counter()
                with driver.session(database='neo4j') as fresh:
                    result = fresh.run('CALL gview.nativeQuery($query,$params,$views) '
                                       'YIELD seconds,rows,viewRows RETURN seconds,rows,viewRows',
                                       {'query': 'CYPHER runtime=slotted\n' + body, 'params': params, 'views': views})
                    record = result.single(strict=True)
                    result.consume()
                return (time.perf_counter() - start, record['seconds'],
                        [list(r) for r in record['rows']], record['viewRows'])

            def plain(text, params):
                start = time.perf_counter()
                with driver.session(database='neo4j') as fresh:
                    rows = [list(r.values()) for r in fresh.run(text, params)]
                return time.perf_counter() - start, rows

            t0 = time.perf_counter()
            for f in sorted((database / 'data').rglob('*')):
                if f.is_file():
                    with f.open('rb') as handle:
                        while handle.read(1 << 24):
                            pass
            preread = time.perf_counter() - t0
            t0 = time.perf_counter()
            session.run('CALL apoc.warmup.run(true,true,true)').consume()
            emit(setup_log, {'kind': 'warmup', 'os_preread_seconds': preread,
                             'apoc_warmup_seconds': time.perf_counter() - t0})
            for query in queries:
                name = query['query']
                body = (QUERY_ROOT / 'optimized' / directory / query['file']).read_text()
                baseline = (ROOT / query['baseline']).read_text() if a.check_baseline else None
                views = catalog['query_views'][name]
                cases = query['cases']
                if a.groups == 'default':
                    cases = cases[:1]
                elif a.groups != 'all':
                    cases = cases[:int(a.groups)]
                for group, case in enumerate(cases, 1):
                    params = ft.decode_parameters(case['bindings'])
                    for definition in dynamic.get(name, []):
                        refresh = refresh_view(definition, case, ft,
                                               out / 'setup' / name / f'p{group}', a.workload)
                        t0 = time.perf_counter()
                        event = session.run('CALL gview.refresh($definition) YIELD row RETURN row',
                                            definition=refresh).single(strict=True)['row']
                        emit(setup_log, {'query': name, 'parameter': group, 'kind': 'parameter-build',
                                         'client_seconds': time.perf_counter() - t0, **event})
                    used = {k: v for k, v in params.items() if f'${k}' in body}
                    reference = None
                    if baseline is not None:
                        base_params = {k: v for k, v in params.items() if f'${k}' in baseline}
                        seconds, rows = plain(baseline, base_params)
                        reference = ft.canonical(rows)
                        emit(samples, {'query': name, 'parameter': group, 'phase': 'baseline-check',
                                       'seconds': seconds, 'result_rows': len(rows), 'rows': reference})
                    for phase, rounds in (('warmup', 1), ('performance', a.reps)):
                        for iteration in range(1, rounds + 1):
                            seconds, jvm_seconds, rows, view_rows = native(body, used, views)
                            canonical = ft.canonical(rows)
                            item = {'query': name, 'parameter': group, 'phase': phase, 'iteration': iteration,
                                    'seconds': seconds, 'jvm_seconds': jvm_seconds, 'view_rows': view_rows,
                                    'result_rows': len(rows), 'parameters': case.get('raw', {}), 'rows': canonical}
                            if reference is not None:
                                item['equal_baseline'] = bool(ft.equal(canonical, reference))
                                if not item['equal_baseline']:
                                    failures.append((name, group, phase, iteration))
                            emit(samples, item)
                for graph in catalog.get('graphs', {}).get(name, []):
                    session.run('CALL gds.graph.drop($g,false)', g=graph).consume()
    finally:
        (out / 'STOP').write_text('stop\n')
        try:
            process.wait(timeout=600)
        except subprocess.TimeoutExpired:
            process.kill()
        log.close()
    (out / 'check.json').write_text(json.dumps({'mismatches': failures}, indent=2) + '\n')
    if failures:
        raise SystemExit(f'{len(failures)} baseline mismatches (see check.json)')
    (out / 'DONE').write_text('done\n')


if __name__ == '__main__':
    main()
