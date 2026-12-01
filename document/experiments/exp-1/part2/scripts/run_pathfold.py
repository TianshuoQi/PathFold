#!/usr/bin/env python3
"""Measure Neo4j-PathFold BI optimized queries against one validated baseline."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import time

import support as s

HERE = s.HERE
QUERIES = s.QUERIES
DYNAMIC = (2, 8, 12, 13, 15, 16)
PROJECTED = (15, 19, 20)
SETUP_PROJECTED = ()
STATIC = (3, 5, 6, 10, 11, 14, 19, 20)
VIEW_READ_TOKENS = {
    2: ('countWindow1', 'countWindow2'),
    3: ('ROOT_POST', 'BI11_PERSON_COUNTRY'),
    4: ('ROOT_POST',),
    5: ('likeCount', 'replyCount'), 6: ('likeCount',),
    8: ('bi8MessageCount',), 9: ('ROOT_POST',),
    10: ('countryName',), 11: ('BI11_PERSON_COUNTRY',),
    12: ('bi12MessageCount',), 13: ('bi13MessageCount',),
    14: ('bi14_case1_fwd', 'bi14_case4_rev'),
    15: ('bi15_weight', 'gds.graph.project'),
    16: ('bi16MessageCountA', 'bi16MessageCountB'),
    17: ('ROOT_POST',), 19: ('bi19_optimized',),
    20: ('bi20_optimized',),
}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sql_path(area: str, q: int) -> Path:
    return HERE / area / 'pathfold' / f'bi-{q}.cypher'


def sql_text(area: str, q: int) -> str:
    return sql_path(area, q).read_text()


def static_sql(q: int) -> str:
    text = sql_text('setup', q)
    if q == 3:
        marker = '// SOURCE: Neo4j/queries/index/ldbc-bi/bi11/index.cypher'
        if text.count(marker) != 1:
            raise RuntimeError('BI3 shared ROOT_POST and BI11 country sections changed')
        text = text.split(marker, 1)[0]
    return text


def clean_setup(text: str) -> str:
    return '\n'.join(line for line in text.splitlines()
                     if not line.lstrip().startswith('//'))


def validate_projection_placement() -> None:
    for q in STATIC + DYNAMIC:
        if 'gds.graph.project' in clean_setup(static_sql(q) if q in STATIC else sql_text('setup', q)).lower():
            raise RuntimeError(f'BI{q}: GDS projection remains in setup')
    for q in PROJECTED:
        query = sql_text('queries', q).lower()
        if 'gds.graph.project' not in query or 'gds.shortestpath' not in query:
            raise RuntimeError(f'BI{q}: GDS projection and path search must both be timed')
    for q in (10,) + SETUP_PROJECTED:
        if 'gds.graph.project' in sql_text('queries', q).lower():
            raise RuntimeError(f'BI{q}: GDS projection must not be inside query timing')
    if 'apoc.path.subgraphnodes' not in sql_text('queries', 10).lower():
        raise RuntimeError('BI10 must use the baseline APOC path search')


def project_static_graphs(engine, output: Path) -> None:
    """Match the baseline BI19/BI20 query-only GDS timing boundary."""
    for q in SETUP_PROJECTED:
        path = s.ROOT / f'Neo4j/queries/optimized/ldbc-bi/bi-{q}.cypher'
        started = time.perf_counter()
        prefix, marker, _ = path.read_text().partition('\nWITH graphName\n')
        if not marker:
            raise RuntimeError(f'BI{q}: optimized query has no GDS projection boundary')
        source = prefix + '\nRETURN graphName\n'
        engine.setup({'text': source, 'sha256': s.common.digest(source.encode())}, {})
        name = f'bi{q}_optimized'
        _, rows = engine.execute(
            'CALL gds.graph.list($name) YIELD nodeCount,relationshipCount '
            'RETURN nodeCount,relationshipCount', {'name': name}, timed=False)
        if len(rows) != 1 or rows[0][0] <= 0 or rows[0][1] <= 0:
            raise RuntimeError(f'BI{q}: setup-time GDS graph is missing or empty')
        s.record(output / 'setup.jsonl', {
            'query': f'BI{q}', 'phase': 'static-projection',
            'source_sha256': s.common.digest(source.encode()), 'seconds': time.perf_counter()-started,
            'nodes': rows[0][0], 'relationships': rows[0][1], 'status': 'PASS'})


def setup(engine, text: str, q: int, phase: str, output: Path,
          params: dict | None = None, parameter: int | None = None) -> None:
    source = clean_setup(text)
    started = time.perf_counter()
    engine.setup({'text': source, 'sha256': s.common.digest(source.encode())}, params or {})
    record = {'query': f'BI{q}', 'phase': phase, 'parameter': parameter,
              'source_sha256': s.common.digest(text.encode()),
              'executed_sha256': s.common.digest(source.encode()),
              'seconds': time.perf_counter()-started, 'status': 'PASS'}
    s.record(output / 'setup.jsonl', record)


def configure(args, database: Path) -> dict:
    return {'timeout_seconds': args.timeout, 'isolated_query_sessions': True,
            'paths': {'database_root': str(args.root_dir),
                      'neo4j_home': str(args.neo4j_home),
                      'java_home': str(args.java_home),
                      'plugin_dirs': [str(args.plugin_dir)]},
            'databases': {'neo4j': {'bi_optimized': str(database)}}}


def paths(args):
    base = args.root_dir / 'experiments/exp1/part2/neo4j/bi-sf10/runs'
    run = base / args.run_id
    return run, run / 'databases/optimized', run / 'optimized'


def baseline_identity(args, run: Path) -> dict:
    cases = s.all_cases(args.dataset)
    _, identity = s.load_reference(args.baseline_run, list(QUERIES), cases,
                                   args.dataset, require_complete=not args.defer_baseline_comparison)
    if run.exists():
        receipt = json.loads((run / 'baseline-reference.json').read_text())
        if receipt != identity:
            raise RuntimeError('baseline reference changed after preparation')
    return identity


def reference_links(args, run: Path, identity: dict) -> None:
    # The baseline samples are referenced from the completed independent run,
    # never executed or copied as new timing samples.
    (run / 'baseline').symlink_to(args.baseline_run / 'baseline', target_is_directory=True)
    (run / 'run.json').write_bytes((args.baseline_run / 'run.json').read_bytes())
    (run / 'baseline-reference.json').write_text(json.dumps(identity, indent=2) + '\n')


def verify_runtime(baseline_run: Path, runtime: dict) -> None:
    old = json.loads((baseline_run / 'baseline/runtime.json').read_text())
    for key in ('components', 'plugins'):
        if old.get(key) != runtime.get(key):
            raise RuntimeError(f'Neo4j baseline/optimized runtime differs in {key}')
    def java_release(value):
        return '\n'.join(line for line in value.splitlines()
                         if not line.startswith('Picked up JAVA_TOOL_OPTIONS:'))
    if java_release(old.get('java_version', '')) != java_release(runtime.get('java_version', '')):
        raise RuntimeError('Neo4j baseline/optimized Java release differs')
    resource_keys = ('server.memory.heap.initial_size', 'server.memory.heap.max_size',
                     'server.memory.pagecache.size', 'dbms.memory.transaction.total.max')
    def resources(value):
        return {key: next((line for line in value['configuration'].splitlines()
                           if line.startswith(key + '=')), None) for key in resource_keys}
    if resources(old) != resources(runtime):
        raise RuntimeError('Neo4j baseline/optimized memory configuration differs')


def input_identity(args, database: Path, identity: dict) -> dict:
    return {'status': 'DECLARED', 'dataset': args.dataset,
            'purpose': 'formal-exp1' if args.dataset == 'bi-sf10' else 'protocol-validation',
            'formal_sf10_eligible': args.dataset == 'bi-sf10' and not args.defer_baseline_comparison,
            'defer_baseline_comparison': args.defer_baseline_comparison,
            'database': str(database),
            'parameter_csv_sha256': digest(s.ROOT / f'parameters/{args.dataset}/experiment-benchmark.csv'),
            'baseline_reference': identity,
            'source_database': str(args.source_database),
            'reused_static_store': args.reuse_static,
            'optimized_query_sha256': {f'BI{q}': digest(sql_path('queries', q)) for q in QUERIES},
            'setup_sha256': {f'BI{q}': digest(sql_path('setup', q)) for q in QUERIES},
            'projection_timed': list(PROJECTED),
            'projection_in_setup': list(SETUP_PROJECTED), 'cases': 10,
            'warmups': 1, 'repetitions': 3}


def validate_reused_source(args) -> dict:
    old_run = json.loads((args.static_run / 'run.json').read_text())
    ready = json.loads((args.static_run / 'optimized/readiness.json').read_text())
    old_runtime = json.loads((args.static_run / 'optimized/runtime.json').read_text())
    archived_sql = json.loads((args.static_run / 'queries.json').read_text())
    if (old_run.get('parameter_source_sha256') != digest(s.ROOT / f'parameters/{args.dataset}/experiment-benchmark.csv')
        or old_run.get('dataset') != args.dataset or old_run.get('system') != 'neo4j'
        or ready.get('status') != 'PASS' or ready.get('queries') != list(QUERIES)
        or ready.get('all_static_and_initial_parameter_setups_completed') is not True
        or old_runtime.get('database') != str(args.source_database)):
        raise RuntimeError('source optimized store lacks matching complete shared static setup')
    for q in STATIC:
        path = f'Neo4j/queries/index/ldbc-bi/bi{q}/index.cypher'
        source = archived_sql[path]['text']
        if s.exp1.strip(source).strip() != s.exp1.strip(static_sql(q)).strip():
            raise RuntimeError(f'BI{q} shared static setup differs from source optimized store')
    return {'run': str(args.static_run),
            'run_json_sha256': digest(args.static_run / 'run.json'),
            'queries_json_sha256': digest(args.static_run / 'queries.json'),
            'readiness_sha256': digest(args.static_run / 'optimized/readiness.json'),
            'runtime_sha256': digest(args.static_run / 'optimized/runtime.json')}


def verify_reused_static(engine) -> dict:
    checks = {
        'root_post': "MATCH ()-[r:ROOT_POST]->() RETURN count(r)",
        'bi11_person_country': "MATCH ()-[r:BI11_PERSON_COUNTRY]->() RETURN count(r)",
        'bi19_weighted_knows': "MATCH ()-[k:KNOWS]->() WHERE k.weight_bi19 IS NOT NULL RETURN count(k)",
        'bi20_weighted_knows': "MATCH ()-[k:KNOWS]->() WHERE k.bi20_weight IS NOT NULL RETURN count(k)",
    }
    result = {key: engine.execute(query, {}, timed=False)[1][0][0]
              for key, query in checks.items()}
    if any(value <= 0 for value in result.values()):
        raise RuntimeError(f'reused static carrier missing: {result}')
    forum_total = engine.execute('MATCH (f:Forum) RETURN count(f)', {}, timed=False)[1][0][0]
    message_total, message_likes, message_replies = engine.execute(
        'MATCH (m:Message) RETURN count(m),count(m.likeCount),count(m.replyCount)',
        {}, timed=False)[1][0]
    if not (message_total == message_likes == message_replies == result['root_post']):
        raise RuntimeError('reused root or BI5 message counts incomplete')
    person_total, person_likes, person_country = engine.execute(
        'MATCH (p:Person) RETURN count(p),count(p.likeCount),count(p.countryName)',
        {}, timed=False)[1][0]
    if not (person_total == person_likes == person_country):
        raise RuntimeError('reused BI6 or BI10 Person properties incomplete')
    knows_total, knows_bi14 = engine.execute(
        'MATCH ()-[k:KNOWS]->() RETURN count(k),count(k.bi14_case1_fwd)',
        {}, timed=False)[1][0]
    if knows_total != knows_bi14:
        raise RuntimeError('reused BI14 KNOWS counts incomplete')
    return {**result, 'forums': forum_total, 'messages': message_total,
            'people': person_total, 'knows': knows_total}


def prepare(args, run: Path, database: Path, output: Path) -> None:
    if run.exists():
        raise RuntimeError('prepare requires a fresh run ID and independent database')
    validate_projection_placement()
    identity = baseline_identity(args, run)
    if args.dataset == 'bi-sf10' and not args.reuse_static:
        baseline_meta = json.loads((args.baseline_run / 'run.json').read_text())
        if baseline_meta.get('source_database') != str(args.source_database):
            raise RuntimeError('SF10 PathFold source graph differs from baseline source')
    static_source = validate_reused_source(args) if args.reuse_static else None
    s.exp1.copy_database(args.source_database, database)
    run.mkdir(parents=True, exist_ok=True)
    reference_links(args, run, identity)
    output.mkdir()
    temp = run / 'tmp'
    temp.mkdir()
    for key in ('TMPDIR', 'TMP', 'TEMP'):
        os.environ[key] = str(temp)
    os.environ['JAVA_TOOL_OPTIONS'] = '-Djava.io.tmpdir=' + str(temp)
    inputs = input_identity(args, database, identity)
    (output / 'inputs.json').write_text(json.dumps(inputs, indent=2) + '\n')
    with s.common.Engine('neo4j', 'bi', 'optimized', configure(args, database), output) as engine:
        verify_runtime(args.baseline_run, engine.runtime)
        (output / 'runtime.json').write_text(json.dumps(s.common.safe(engine.runtime), indent=2) + '\n')
        if args.reuse_static:
            reused_inventory = verify_reused_static(engine)
        else:
            for q in STATIC:
                setup(engine, static_sql(q), q, 'static-build', output)
            reused_inventory = None
        message_count = engine.execute('MATCH (m:Message) RETURN count(m)', {}, timed=False)[1][0][0]
        root_count = engine.execute('MATCH ()-[r:ROOT_POST]->() RETURN count(r)', {}, timed=False)[1][0][0]
        if root_count != message_count:
            raise RuntimeError(f'ROOT_POST incomplete: {root_count}/{message_count}')
        (run / 'prepare.json').write_text(json.dumps({
            'status': 'PASS', 'database': str(database), 'inputs_sha256': digest(output / 'inputs.json'),
            'baseline_reference': identity, 'static_setup_count': 0 if args.reuse_static else len(STATIC),
            'reused_static_source': static_source, 'reused_static_inventory': reused_inventory,
            'shared_ROOT_POST_count': root_count, 'projection_timed': list(PROJECTED),
            'projection_in_setup': list(SETUP_PROJECTED)}, indent=2) + '\n')
    print(json.dumps({'status': 'PASS', 'stage': 'prepare', 'run': str(run),
                      'static_setup_count': 0 if args.reuse_static else len(STATIC),
                      'reused_static_store': args.reuse_static}), flush=True)


def validate_all(args, run: Path, database: Path, output: Path) -> None:
    """Check one authoritative case per query on a disposable prepared run."""
    validate_projection_placement()
    identity = baseline_identity(args, run)
    receipt = json.loads((run / 'prepare.json').read_text())
    expected_inputs = input_identity(args, database, identity)
    if (receipt.get('status') != 'PASS' or receipt.get('database') != str(database)
        or receipt.get('inputs_sha256') != digest(output / 'inputs.json')
        or json.loads((output / 'inputs.json').read_text()) != expected_inputs):
        raise RuntimeError('prepared database/query identity changed')
    validation = run / 'alignment-check'
    if validation.exists() or (output / 'samples.jsonl').exists():
        raise RuntimeError('validation requires a fresh prepared run without timing samples')
    validation.mkdir()
    cases = s.all_cases(args.dataset)
    reference, _ = s.load_reference(
        run, list(QUERIES), cases, args.dataset,
        require_complete=not args.defer_baseline_comparison)
    checks = []
    plans = []
    with s.common.Engine('neo4j', 'bi', 'optimized', configure(args, database), validation) as engine:
        verify_runtime(args.baseline_run, engine.runtime)
        project_static_graphs(engine, validation)
        for q in QUERIES:
            row = cases[q][1 if q == 3 else 0]
            parameter = int(row['sample_index'])
            params = s.exp1.bindings(row, 'neo4j')
            if q in DYNAMIC:
                setup(engine, sql_text('setup', q), q, 'parameter-build', validation,
                      params, parameter)
            query = s.exp1.strip(sql_text('queries', q))
            if not all(token in query for token in VIEW_READ_TOKENS[q]):
                raise RuntimeError(f'BI{q} optimized query does not read its carrier')
            _, plan = engine.execute('EXPLAIN ' + query, params, timed=False)
            _, actual = engine.execute(query, params, timed=False)
            key = (q, parameter, 'warmup', 1)
            if key in reference and not s.common.equal(s.common.safe(actual), reference[key]['rows']):
                raise RuntimeError(f'BI{q} parameter {parameter}: baseline output differs')
            checks.append({'query': f'BI{q}', 'parameter': parameter,
                           'parameters': json.loads(row['parameters']),
                           'query_sha256': digest(sql_path('queries', q)),
                           'ordered_equal': True if key in reference else None,
                           'baseline_comparison': 'PASS' if key in reference else 'PENDING_BASELINE',
                           'rows': s.common.safe(actual), 'carrier_read_declared': True,
                           'result_rows': len(actual)})
            plans.append({'query': f'BI{q}', 'parameter': parameter,
                          'plan': s.common.safe(plan)})
            print(json.dumps({'stage': 'validate-all', 'query': f'BI{q}',
                              'parameter': parameter,
                              'status': 'PASS' if key in reference else 'PENDING_BASELINE'}), flush=True)
    (validation / 'plans.json').write_text(json.dumps(plans, indent=2) + '\n')
    (validation / 'acceptance.json').write_text(json.dumps({
        'status': 'PASS' if all(c['ordered_equal'] is True for c in checks) else 'PENDING_BASELINE',
        'dataset': args.dataset,
        'purpose': 'formal-exp1' if args.dataset == 'bi-sf10' else 'protocol-validation',
        'formal_sf10_eligible': False, 'mode': 'validate-all',
        'queries': checks, 'parameter_groups': 1,
        'ordered_results_equal': True if all(c['ordered_equal'] is True for c in checks) else None,
        'baseline_reference': identity,
        'parameter_csv_sha256': digest(s.ROOT / f'parameters/{args.dataset}/experiment-benchmark.csv'),
        'measurement_allowed_in_this_run': False}, indent=2) + '\n')


def measure(args, run: Path, database: Path, output: Path) -> None:
    validate_projection_placement()
    identity = baseline_identity(args, run)
    receipt = json.loads((run / 'prepare.json').read_text())
    expected = input_identity(args, database, identity)
    if (receipt.get('status') != 'PASS' or receipt.get('database') != str(database)
        or receipt.get('inputs_sha256') != digest(output / 'inputs.json')
        or json.loads((output / 'inputs.json').read_text()) != expected):
        raise RuntimeError('prepared database/query identity changed')
    if (output / 'samples.jsonl').exists() or (output / 'acceptance.json').exists():
        raise RuntimeError('samples already exist; use a new run ID')
    if (run / 'alignment-check').exists():
        raise RuntimeError('alignment check modified this store; measure a fresh prepared run')
    cases = s.all_cases(args.dataset)
    reference, _ = s.load_reference(
        run, list(QUERIES), cases, args.dataset,
        require_complete=not args.defer_baseline_comparison)
    with s.common.Engine('neo4j', 'bi', 'optimized', configure(args, database), output) as engine:
        verify_runtime(args.baseline_run, engine.runtime)
        (output / 'measurement-runtime.json').write_text(json.dumps(s.common.safe(engine.runtime), indent=2) + '\n')
        project_static_graphs(engine, output)
        sample_count = 0
        for q in QUERIES:
            query = s.exp1.strip(sql_text('queries', q))
            query_hash = digest(sql_path('queries', q))
            for row in cases[q]:
                parameter = int(row['sample_index'])
                params = s.exp1.bindings(row, 'neo4j')
                if q in DYNAMIC:
                    setup(engine, sql_text('setup', q), q, 'parameter-build', output, params, parameter)
                for phase, repetitions in (('warmup', (1,)), ('performance', (1, 2, 3))):
                    for iteration in repetitions:
                        seconds, values = engine.execute(query, params, timed=True)
                        key = (q, parameter, phase, iteration)
                        if key in reference and not s.common.equal(s.common.safe(values), reference[key]['rows']):
                            raise RuntimeError(f'BI{q} parameter {parameter} {phase}/{iteration}: baseline output differs')
                        item = {'query': f'BI{q}', 'parameter': parameter,
                                'phase': phase, 'iteration': iteration,
                                'parameters': json.loads(row['parameters']),
                                'seconds': seconds, 'rows': values,
                                'baseline_comparison': 'PASS' if key in reference else 'PENDING_BASELINE',
                                'query_sha256': query_hash,
                                'projection_timed': q in PROJECTED,
                                'schedule': 'parameter-major-build-once',
                                'purpose': 'formal-exp1' if args.dataset == 'bi-sf10'
                                           else 'protocol-validation'}
                        s.common.emit(output / 'samples.jsonl', item)
                        sample_count += 1
                print(json.dumps({'query': f'BI{q}', 'parameter': parameter,
                                  'samples': sample_count, 'status': 'PASS'}), flush=True)
        if sample_count != len(QUERIES) * 10 * 4:
            raise RuntimeError(f'incomplete optimized-only measurement: {sample_count}')
        (output / 'acceptance.json').write_text(json.dumps({
            'status': 'MEASURED_PENDING_BASELINE' if len(reference) < sample_count else 'PASS',
            'dataset': args.dataset,
            'purpose': 'formal-exp1' if args.dataset == 'bi-sf10' else 'protocol-validation',
            'formal_sf10_eligible': args.dataset == 'bi-sf10' and len(reference) == sample_count,
            'queries': list(QUERIES),
            'baseline_reference': identity, 'sample_count': sample_count,
            'ordered_results_equal': True if len(reference) == sample_count else None,
            'baseline_compared_samples': len(reference),
            'baseline_pending_samples': sample_count - len(reference),
            'projection_timed': list(PROJECTED),
            'projection_in_setup': list(SETUP_PROJECTED)}, indent=2) + '\n')
    print(json.dumps({'status': 'MEASURED_PENDING_BASELINE' if len(reference) < sample_count else 'PASS', 'stage': 'measure',
                      'samples': sample_count, 'run': str(run)}), flush=True)


def verify(args, run: Path, database: Path, output: Path) -> None:
    identity = baseline_identity(args, run)
    inputs = input_identity(args, database, identity)
    if json.loads((output / 'inputs.json').read_text()) != inputs:
        raise RuntimeError('inputs changed')
    acceptance = json.loads((output / 'acceptance.json').read_text())
    allowed = {'PASS', 'MEASURED_PENDING_BASELINE'} if args.defer_baseline_comparison else {'PASS'}
    if acceptance.get('status') not in allowed or acceptance.get('sample_count') != 680:
        raise RuntimeError('optimized-only acceptance missing/incomplete')
    samples = s.read_samples(output / 'samples.jsonl', 'pathfold',
                             s.all_cases(args.dataset), args.dataset)
    reference, _ = s.load_reference(
        run, list(QUERIES), s.all_cases(args.dataset), args.dataset,
        require_complete=not args.defer_baseline_comparison)
    for key, item in samples.items():
        q = key[0]
        if item.get('query_sha256') != inputs['optimized_query_sha256'][f'BI{q}']:
            raise RuntimeError(f'BI{q} sample query hash differs')
        if item.get('projection_timed') is not (q in PROJECTED):
            raise RuntimeError(f'BI{q} timed projection marker differs')
        if key in reference and not s.common.equal(item['rows'], reference[key]['rows']):
            raise RuntimeError(f'baseline output differs: {key}')
        if args.defer_baseline_comparison:
            expected_status = 'PASS' if key in reference else 'PENDING_BASELINE'
            if item.get('baseline_comparison') != expected_status:
                raise RuntimeError(f'baseline comparison marker differs: {key}')
    if args.defer_baseline_comparison:
        pending = len(samples) - len(reference)
        if (acceptance.get('baseline_pending_samples') != pending or
            acceptance.get('baseline_compared_samples') != len(reference) or
            acceptance.get('ordered_results_equal') is not (None if pending else True) or
            acceptance.get('status') != ('MEASURED_PENDING_BASELINE' if pending else 'PASS')):
            raise RuntimeError('baseline comparison acceptance coverage differs')
    print(json.dumps({'status': acceptance['status'], 'stage': 'verify', 'samples': len(samples),
                      'run': str(run)}), flush=True)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--stage', choices=('prepare', 'validate-all', 'measure', 'verify'), required=True)
    p.add_argument('--dataset', choices=('bi-sf10',), default='bi-sf10')
    p.add_argument('--root-dir', type=Path, required=True)
    p.add_argument('--run-id', required=True)
    p.add_argument('--baseline-run', type=Path)
    p.add_argument('--defer-baseline-comparison', action='store_true',
                   help='measure against a frozen partial baseline; leave unmatched outputs pending')
    p.add_argument('--source-database', type=Path)
    p.add_argument('--reuse-static', action='store_true',
                   help='clone an already completed optimized store and verify all shared carriers')
    p.add_argument('--static-run', type=Path)
    p.add_argument('--neo4j-home', type=Path, default=os.environ.get('NEO4J_HOME'),
                   required='NEO4J_HOME' not in os.environ)
    p.add_argument('--java-home', type=Path, default=os.environ.get('JAVA_HOME'),
                   required='JAVA_HOME' not in os.environ)
    p.add_argument('--plugin-dir', type=Path, required=True)
    p.add_argument('--timeout', type=int, default=7200)
    args = p.parse_args()
    if args.dataset == 'bi-sf10' and (args.baseline_run is None or
                                       args.source_database is None):
        p.error('SF10 requires explicit --baseline-run and --source-database')
    if args.dataset == 'bi-sf10' and args.reuse_static and args.static_run is None:
        p.error('SF10 --reuse-static requires explicit --static-run')
    args.root_dir = args.root_dir.resolve()
    args.baseline_run = args.baseline_run.resolve()
    args.source_database = args.source_database.resolve()
    args.static_run = args.static_run.resolve() if args.static_run else None
    args.neo4j_home = args.neo4j_home.resolve()
    args.java_home = args.java_home.resolve()
    args.plugin_dir = args.plugin_dir.resolve()
    if not args.run_id or '/' in args.run_id or args.run_id in ('.', '..'):
        p.error('run-id must be one directory name')
    run, database, output = paths(args)
    temp = run / 'tmp'
    if args.stage != 'prepare':
        if not (run / 'prepare.json').is_file():
            p.error('validate-all/measure/verify requires a completed fresh prepare')
    if args.stage in ('validate-all', 'measure'):
        temp.mkdir(parents=True, exist_ok=True)
        for key in ('TMPDIR', 'TMP', 'TEMP'):
            os.environ[key] = str(temp)
        os.environ['JAVA_TOOL_OPTIONS'] = '-Djava.io.tmpdir=' + str(temp)
    if args.stage == 'prepare':
        prepare(args, run, database, output)
    elif args.stage == 'validate-all':
        validate_all(args, run, database, output)
    elif args.stage == 'measure':
        measure(args, run, database, output)
    else:
        verify(args, run, database, output)


if __name__ == '__main__':
    main()
