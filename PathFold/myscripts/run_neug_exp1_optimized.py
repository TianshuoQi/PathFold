"""Continue NeuG Exp1 Part1 only after its complete baseline stage."""
import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
import sys
from string import Template
from types import SimpleNamespace

from run_neug_exp1_baseline import SOURCE, NeuGEngine, disk, module, select_queries, source_identity, dataset_directory, protocol_directory


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root-dir', type=Path, required=True)
    parser.add_argument('--docs-root', type=Path, required=True)
    parser.add_argument('--build-dir', type=Path, required=True)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--dataset', choices=('bi-sf1', 'bi-sf10'), default='bi-sf1')
    parser.add_argument('--queries', default='')
    parser.add_argument('--bi15-preflight', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    dataset = disk(dataset_directory(args.root_dir, args.dataset))
    run = disk(dataset / 'runs' / args.run_id)
    build = disk(args.build_dir)
    assert (run / 'run.json').exists(), 'Baseline run must already be initialized'
    identity = json.loads((run / 'run.json').read_text())
    assert identity['dataset'] == args.dataset, 'Dataset differs from baseline'
    stage = 'bi15-preflight' if args.bi15_preflight else 'optimized'
    output = disk(run / stage)
    output.mkdir(exist_ok=False)
    log = (output / 'driver.log').open('w', buffering=1)
    os.dup2(log.fileno(), 1); os.dup2(log.fileno(), 2)
    for key in ('TMPDIR', 'TMP', 'TEMP'):
        os.environ[key] = str(run / 'tmp')
    sys.dont_write_bytecode = True
    os.environ.update(PYTHONDONTWRITEBYTECODE='1', PYTHONPYCACHEPREFIX=str(run / 'cache'), XDG_CACHE_HOME=str(run / 'cache'),
                      GLOG_v='2' if args.bi15_preflight else '0', GLOG_log_dir=str(output))
    os.environ.pop('DEBUG', None)
    # Exp-1 must let the rewriter choose among all installed FILL indexes.
    # Do not inherit a target allowlist from a previous diagnostic run.
    os.environ.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS', None)
    os.environ['NEUG_REQUIRE_LINEAR_FILL'] = '1'
    if not (run / 'baseline-complete.json').exists():
        raise RuntimeError('Complete baseline before starting optimized measurement')
    baseline_runtime = json.loads((run / 'baseline/runtime.json').read_text())
    assert hashlib.sha256((build / 'src/libneug.so').read_bytes()).hexdigest() == baseline_runtime['library_sha256'], 'Engine changed after baseline'
    assert source_identity(args.docs_root) == baseline_runtime['source_identity'], 'Source or adapters changed after baseline'
    sys.path[:0] = [str(build / 'tools/python_bind'), str(SOURCE / 'tools/python_bind'),
        str(protocol_directory(args.docs_root))]
    part = module('neug_exp1_optimized_protocol', protocol_directory(args.docs_root) / 'run_exp1_part1.py')
    helpers = module('neug_exp1_statement_splitter', protocol_directory(args.docs_root) / 'neug_experiment.py')
    queries = select_queries(part, args.queries)
    assert identity['queries'] == queries, 'Query selection differs from baseline'
    sample_count = len(queries) * 10 * 4
    # countryName is shared through BI3; the online weight definitions serve
    # both BI19 and BI20. Avoid registering duplicate owners for those columns.
    part.STATIC['neug'] = (2, 3, 4, 5, 6, 8, 11, 13, 14, 16, 19)
    part.DYNAMIC = (2, 8, 12, 13, 15, 16)
    selected = json.loads((args.docs_root / 'NeuG/queries/automatic-selected.json').read_text())['queries']
    templates = {int(q['query'][2:]): args.docs_root / 'NeuG/queries' / q['baseline']
                 for q in selected if q['workload'] == 'bi'}
    part.source_file = lambda system, kind, q: templates[q]
    part.index_file = lambda system, q, parameter=False: args.docs_root / 'NeuG/queries/index/ldbc-bi' / f'bi{q}' / ('parameter.cypher' if parameter else 'index.cypher')
    files = json.loads((run / 'queries.json').read_text())
    for path in templates.values():
        assert part.source(path)['sha256'] == files[str(path.relative_to(part.REPO))]['sha256'], 'Query changed after baseline'
    roles = {}
    manifest_path = args.docs_root / 'experiments/exp-1/manifest.json'
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    published = manifest.get('setup', {}).get('neug', {}).get('bi', [])
    if published:
        # Exp-1 defines one shared catalog. Some BI queries contribute several
        # setup files and others reuse an index built for an earlier query.
        static_paths = {}
        parameter_paths = {}
        def register(record, number, parameter):
            path = args.docs_root / record['path']
            key = str(path.relative_to(part.REPO))
            files[key] = part.source(path)
            if files[key]['sha256'] != record['sha256']:
                raise ValueError(f'Exp-1 source hash mismatch for {key}')
            roles[key] = (number, parameter)
            (run / 'query-sources' / (record['sha256'] + '.cypher')).write_text(files[key]['text'])
            return path
        for record in published:
            number = int(Path(record['path']).parent.name.removeprefix('bi'))
            static_paths.setdefault(number, []).append(register(record, number, False))
        for case in manifest['queries']:
            setup = case.get('engines', {}).get('neug', {}).get('parameter_setup')
            if case['workload'] == 'bi' and setup:
                number = int(case['query'][2:])
                parameter_paths[number] = register(setup, number, True)
        part.STATIC['neug'] = tuple(static_paths)
        part.DYNAMIC = tuple(parameter_paths)
        part.index_files = lambda system, q: static_paths.get(q, [])
        part.index_file = lambda system, q, parameter=False: parameter_paths[q]
    else:
        for parameter, index_queries in [(False, part.STATIC['neug']), (True, part.DYNAMIC)]:
            for q in index_queries:
                logical = part.index_file('neug', q, parameter and q != 15)
                origin = logical
                if q == 11:
                    origin = SOURCE / 'tests/rewrite/inputs/bi-location-row.cypher'
                elif q == 19:
                    origin = args.docs_root / 'NeuG/queries/index/ldbc-bi/weighted-online/index.cypher'
                elif q == 15:
                    origin = args.docs_root / 'NeuG/queries/index/ldbc-bi/bi15/automatic.cypher'
                elif q == 12:
                    origin = SOURCE / 'tests/rewrite/inputs/bi12-count.cypher'
                text = origin.read_text(); key = str(logical.relative_to(part.REPO))
                files[key] = dict(path=key, origin=str(origin), text=text, sha256=part.common.digest(text.encode()))
                roles[key] = (q, parameter)
                (run / 'query-sources' / (files[key]['sha256'] + '.cypher')).write_text(text)
        part.index_files = lambda system, q: [part.index_file(system, q)]
    (output / 'sources.json').write_text(json.dumps(files, indent=2) + '\n')
    class OptimizedEngine(NeuGEngine):
        def execute(self, text, params, timed=True):
            if os.environ.get('NEUG_INDEX_REWRITE_ALLOW_TARGETS'):
                raise RuntimeError('Exp-1 rewrite target allowlist is forbidden')
            if text.lstrip().upper().startswith('EXPLAIN '):
                # Follow the existing NeuG Exp1 adapter's catalog preflight:
                # the execution API does not provide EXPLAIN. Do not add an
                # unreported query execution before the prescribed warmup.
                rows = list(self.conn.execute('CALL SHOW_INDEXES() RETURN *'))
                return 0.0, [dict(check='live FILL catalog', indexes=rows,
                                 physical_plan_checked=False, reason='NeuG EXPLAIN API unavailable')]
            os.environ['NEUG_DISABLE_INDEX_REWRITE'] = '0'
            if (getattr(self, '_bi15_pending', False) and
                    part.strip(text) == part.strip(templates[15].read_text())):
                # Reject an unhit parameter window before the first formal
                # sample. Capturing/inspecting evidence is outside the timer
                # owned by NeuGEngine.execute.
                evidence = output / f'bi15-window-{self._bi15_generation:02d}-rewrite.log'
                saved = os.dup(2)
                try:
                    with evidence.open('w') as handle:
                        os.dup2(handle.fileno(), 2)
                        result = super().execute(text, params, timed=timed)
                finally:
                    os.dup2(saved, 2)
                    os.close(saved)
                log_text = evidence.read_text(errors='replace')
                hit = ('Successfully applied online window aggregate index' if published else
                       'Successfully applied indexed aggregate SET')
                assert hit in log_text, f'BI15 window did not commit the expected rewrite: {hit}'
                if args.bi15_preflight:
                    marker = 'NEUG_PHYSICAL_PLAN ' if published else 'Logical Plan:'
                    plans = [re.split(r'\n[IEWF]\d{8} ', p, maxsplit=1)[0]
                             for p in log_text.split(marker)[1:]]
                    if published:
                        assert any(re.search(r'key\s*\{\s*name: "windowInteractionSum"', plan)
                                   for plan in plans), 'BI15 physical plan must read KNOWS.windowInteractionSum'
                    else:
                        assert any('BI15_WINDOW_SUM' in plan and 'SET_PROPERTY' in plan for plan in plans), \
                            'BI15 preflight selected SET plan must read BI15_WINDOW_SUM'
                self._bi15_pending = False
                return result
            return super().execute(text, params, timed=timed)

        def setup(self, source, params=None):
            assert self.side == 'optimized'
            params = params or {}
            q, parameter = roles[source['path']]
            display = {k: v.date().isoformat() if isinstance(v, dt.datetime) else v for k, v in params.items()}
            os.environ['NEUG_DISABLE_INDEX_REWRITE'] = '1'
            try:
                if parameter and (q in (2, 8, 16) or (published and q == 15)):
                    if q == 15:
                        self._bi15_generation = getattr(self, '_bi15_generation', 0) + 1
                        self._bi15_pending = True
                    self.f.apply_setup(self.conn, self.f.render(f'bi{q}', display), helpers.statements)
                    return
                text = source['text']
                if parameter and q == 15:
                    for owner, name, kind, properties in list(self.conn.execute('CALL SHOW_INDEXES() RETURN *')):
                        if owner.upper() == 'BI15_WINDOW_SUM':
                            list(self.conn.execute('CALL DROP_INDEX(' + self.f.sql_literal(owner) + ',' + self.f.sql_literal(name) + ') RETURN *'))
                    list(self.conn.execute('DROP TABLE IF EXISTS BI15_WINDOW_SUM'))
                    text = Template(text).substitute({k:self.f.sql_literal(v) for k,v in params.items()})
                    self._bi15_generation = getattr(self, '_bi15_generation', 0) + 1
                    self._bi15_pending = True
                if parameter and q in (12, 13):
                    column = f'bi{q}MessageCount'
                    for owner, name, kind, properties in list(self.conn.execute('CALL SHOW_INDEXES() RETURN *')):
                        if owner.upper() == 'PERSON' and column in {x.strip() for x in properties.strip('[]').split(',')}:
                            list(self.conn.execute('CALL DROP_INDEX(' + self.f.sql_literal(owner) + ',' + self.f.sql_literal(name) + ') RETURN *'))
                    if q == 13:
                        text = text.replace('{}', display['endDate'])
                    else:
                        text = Template(text).substitute(
                            startDate='TIMESTAMP(' + self.f.sql_literal(params['startDate'].isoformat(sep=' ', timespec='milliseconds')) + ')',
                            lengthThreshold=self.f.sql_literal(params['lengthThreshold']),
                            languages='[' + ','.join(self.f.sql_literal(v) for v in params['languages']) + ']')
                for statement in helpers.statements(text):
                    sql = part.strip(statement)
                    if not sql:
                        continue
                    # Multiple published BI setup files contain the identical
                    # shared FILL. Reuse only a successfully installed definition.
                    shared = not parameter and sql.upper().startswith('FILL ')
                    if shared and sql in self.static_fills:
                        continue
                    list(self.conn.execute(statement))
                    if shared:
                        self.static_fills.add(sql)
            finally:
                os.environ['NEUG_DISABLE_INDEX_REWRITE'] = '0'

    part.execute_query = lambda engine, text, params, timed=True: engine.execute(text, params, timed=timed)
    parameter_source = args.docs_root / 'parameters' / args.dataset / 'experiment-benchmark.csv'
    assert hashlib.sha256(parameter_source.read_bytes()).hexdigest() == identity['parameter_source_sha256'], 'Authoritative parameters changed after baseline'
    rows = part.collect_parameters(args.dataset)
    with (run / 'parameters.csv').open() as handle:
        assert rows == list(csv.DictReader(handle, delimiter='|')), 'Normalized parameter snapshot differs from authoritative source'
    protocol = SimpleNamespace(cases=10, warmups=1, repetitions=3, resume=False,
                               measure_queries=(), defer_queries=(), dataset=args.dataset)
    emit = part.common.emit; completed = 0

    def progress(path, record):
        nonlocal completed
        emit(path, record)
        if path.name == 'samples.jsonl':
            completed += 1
            with (run / 'progress.log').open('a') as handle:
                handle.write(f"optimized {record['query']} parameter={record['parameter']} {record['phase']} iteration={record['iteration']} seconds={record['seconds']:.6f}\n")
            (run / 'progress.json').write_text(json.dumps(dict(stage='optimized', baseline_completed=sample_count,
                completed=completed, expected=sample_count, latest={k:v for k,v in record.items() if k!='rows'}), default=str) + '\n')
        elif path.name == 'execution.jsonl':
            with (run / 'progress.log').open('a') as handle:
                handle.write(json.dumps(record, default=str) + '\n')

    part.common.emit = progress
    signature = dict(library_sha256=baseline_runtime['library_sha256'],
                     dataset=args.dataset, queries=queries,
                     source_identity=baseline_runtime['source_identity'],
                     adapter_sha256={name: hashlib.sha256((SOURCE / 'myscripts' / name).read_bytes()).hexdigest()
                         for name in ('run_neug_exp1_baseline.py', 'run_neug_exp1_optimized.py')},
                     parameter_sha256=hashlib.sha256((run / 'parameters.csv').read_bytes()).hexdigest(),
                     sources={key: value['sha256'] for key, value in files.items()})
    database = disk(Path(identity['optimized']))
    if args.bi15_preflight:
        if 15 not in queries:
            raise RuntimeError('BI15 preflight requires BI15 in query scope')
        if (database / 'neugdb.lock').exists() or any(p.is_symlink() for p in database.rglob('*')):
            raise RuntimeError('Preflight source must be offline and contain no symlinks')
        destination = disk(output / 'database')
        part.copy_database(database, destination)
        database = destination
    elif 15 in queries:
        # A separate process initializes native logging at VLOG1. Its isolated
        # database and all diagnostic queries never enter the timing tables.
        with (output / 'preflight-launch.log').open('w') as log:
            subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()),
                            *sys.argv[1:], '--bi15-preflight'],
                           stdout=log, stderr=subprocess.STDOUT, check=True)
        proof = json.loads((run / 'bi15-preflight/proof.json').read_text())
        assert proof['signature'] == signature, 'BI15 preflight input identity mismatch'
        assert proof['windows'] == list(range(1, 11)), 'BI15 needs ten selected-plan proofs'
        assert proof['selected_plan_checked'] is True
        assert source_identity(args.docs_root) == signature['source_identity'], 'Source changed during preflight'
        assert hashlib.sha256((build / 'src/libneug.so').read_bytes()).hexdigest() == signature['library_sha256'], 'Engine changed during preflight'
    engine = OptimizedEngine(database, 'optimized', templates, part, args.docs_root, build, dataset=args.dataset)
    engine.static_fills = set()
    try:
        catalog = list(engine.conn.execute('CALL SHOW_INDEXES() RETURN *'))
        assert catalog == [], 'Optimized copy must start unindexed'
        if args.bi15_preflight:
            for query in part.STATIC['neug']:
                for path in part.index_files('neug', query):
                    engine.setup(files[str(path.relative_to(part.REPO))])
            for query in part.DYNAMIC:
                if query not in queries or query == 15:
                    continue
                row = next(row for row in rows if row['query'] == f'bi-{query}')
                source = files[str(part.index_file('neug', query, True).relative_to(part.REPO))]
                engine.setup(source, part.bindings(row, 'neug'))
            windows = []
            source = files[str(part.index_file('neug', 15).relative_to(part.REPO))]
            for row in [row for row in rows if row['query'] == 'bi-15']:
                params = part.bindings(row, 'neug')
                engine.setup(source, params)
                engine.execute(templates[15].read_text(), params, timed=False)
                windows.append(int(row['sample_index']))
            assert windows == list(range(1, 11)) and engine._bi15_generation == 10
            (output / 'proof.json').write_text(json.dumps(dict(signature=signature, windows=windows,
                selected_plan_checked=True, diagnostic_only=True), indent=2) + '\n')
            return
        part.measure(engine, protocol, rows, files, output)
        if 15 in queries:
            assert engine._bi15_generation == 10 and not engine._bi15_pending, 'BI15 must pass ten window gates'
    except Exception:
        import traceback
        traceback.print_exc()
        raise
    finally:
        engine.close()
    assert hashlib.sha256(parameter_source.read_bytes()).hexdigest() == identity['parameter_source_sha256'], 'Authoritative parameters changed during optimized measurement'
    assert completed == sample_count
    result = part.acceptance(protocol, 'neug', run)
    targeted = bool(args.queries)
    (run / 'coverage.json').write_text(json.dumps(dict(validated_queries=len(queries), requested_queries=len(queries),
        query_numbers=queries, blocked={}, complete=True), indent=2) + '\n')
    (run / 'progress.json').write_text(json.dumps(dict(stage='completed', baseline_completed=sample_count,
        optimized_completed=sample_count, requested_coverage_complete=True, blocked_queries=[])) + '\n')
    print('TARGETED COMPLETE' if targeted else 'COMPLETE', result, flush=True)


if __name__ == '__main__':
    main()
