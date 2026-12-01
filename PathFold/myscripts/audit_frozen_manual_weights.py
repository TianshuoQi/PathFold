#!/usr/bin/env python3
"""Compare original17, normalized source, and original SET weights on copies.

The built performance database and original source are read only to this
controller. Audit reference FILLs and original online SETs execute in distinct
new owned copies; BI19/20 cannot overwrite the manual weights being compared.
"""
import argparse
import hashlib
import json
from pathlib import Path
import time

if __package__:
    from . import measure_index_runtime as runtime
    from .index_pipeline_catalog import compare_weight_rows, make_pipeline_catalog
    from .manual_index_catalog import make_catalog
    from .measure_index_pipeline import complete_export, successful_rows, Unqualified
else:
    import measure_index_runtime as runtime
    from index_pipeline_catalog import compare_weight_rows, make_pipeline_catalog
    from manual_index_catalog import make_catalog
    from measure_index_pipeline import complete_export, successful_rows, Unqualified


def compare_three_weight_domains(manual, reference, original_set, expected):
    pairs = {'manual_vs_normalized_source': (reference, manual),
             'original_set_vs_normalized_source': (reference, original_set),
             'manual_vs_actual_original_set': (original_set, manual)}
    comparisons = {name: compare_weight_rows(left, right, complete=True, expected_edge_count=expected)
                   for name, (left, right) in pairs.items()}
    return {'status': 'passed' if all(row['status'] == 'passed' for row in comparisons.values()) else 'failed',
            'comparisons': comparisons}


def audit(manual_database, source_database, build_status, output, *,
          runner, expected_edges, timeout=300):
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    manual_database, source_database = Path(manual_database).resolve(), Path(source_database).resolve()
    audit_db, set_db = output.parent / 'manual-weight-audit-db', output.parent / 'original-set-weight-audit-db'
    if len({audit_db, set_db, manual_database, source_database}) != 4:
        raise ValueError('Original, performance, audit, and original-SET databases must be distinct')
    if expected_edges <= 0:
        raise ValueError('An independent positive expected KNOWS edge count is required')
    build = json.loads(Path(build_status).read_text())
    catalog = make_catalog()
    expected_ids = {c['id'] for c in catalog['candidates']}
    if (set(build.get('built', [])) != expected_ids or build.get('source_unchanged') is not True or
            Path(build.get('sandbox', '')).resolve() != manual_database or
            Path(build.get('source', '')).resolve() != source_database):
        raise ValueError('Original17 build status does not certify this complete source/deployment pair')
    if not (manual_database / '.index-runtime-sandbox').is_file():
        raise ValueError('Manual performance database lacks owned-clone marker')
    guard = runtime.EngineGuard(Path(runner).resolve())
    if guard.digest != build.get('engine_digest'):
        raise ValueError('Engine differs from the original17 build context')
    catalog_pipelines = make_pipeline_catalog(manual_catalog=catalog)
    source_before, manual_before = runtime.snapshot(source_database), runtime.snapshot(manual_database)
    started = time.monotonic()
    report = {'format': 'frozen_original_manual_weight_audit_v1', 'status': 'running',
              'source': str(source_database), 'manual_performance_database': str(manual_database),
              'audit_database': str(audit_db), 'original_set_database': str(set_db),
              'engine_digest': guard.digest, 'expected_edges': expected_edges,
              'catalog_sha256': runtime.fingerprint(catalog),
              'build_status_sha256': hashlib.sha256(Path(build_status).read_bytes()).hexdigest(),
              'source_snapshot_sha256': runtime.fingerprint(source_before),
              'manual_snapshot_sha256': runtime.fingerprint(manual_before),
              'pipelines': {}, 'original_database_queries_executed': False,
              'manual_performance_database_queries_executed': False,
              'consumer_results_qualified': False}

    def save():
        report['elapsed_seconds'] = time.monotonic() - started
        runtime.dump(output / 'report.json', report)

    def execute(db, stem, queries=(), commands=()):
        result = runtime.run_batch(Path(runner).resolve(), db, list(queries), output, stem,
            commands=commands, runs=1, warmup=0, max_rows=expected_edges + 1,
            timeout=timeout, guard=guard)
        return successful_rows(result, [q['id'] for q in queries])

    save()
    try:
        runtime.clone_owned_database(manual_database, audit_db, 'original17-full-weight-audit-only')
        runtime.clone_owned_database(source_database, set_db, 'actual-original-SET-weight-audit-only')
        probes = next(iter(catalog_pipelines['pipelines'].values()))['validation']['probes']
        topology = execute(set_db, 'topology', [
            {'id': name, 'cypher': probes[name], 'ordered': True, 'export_rows': True}
            for name in ('edge_count', 'unique_knows_endpoint_violations')])
        counts = complete_export(topology['edge_count'], 1)
        if counts != [[expected_edges]]:
            raise Unqualified('Independent edge count differs from expected snapshot: ' + repr(counts))
        if complete_export(topology['unique_knows_endpoint_violations'], 3):
            raise Unqualified('KNOWS endpoint keys are not unique')
        report['topology_qualified'] = True
        save()
        for name, pipeline in catalog_pipelines['pipelines'].items():
            row = report['pipelines'][name] = {'status': 'running'}
            validation, producer = pipeline['validation'], pipeline['producer']
            execute(audit_db, name + '-reference-fill', commands=validation['reference_commands'])
            audited = execute(audit_db, name + '-manual-reference-export', [{
                'id': 'weights', 'cypher': validation['probes']['complete_weight_rows'],
                'ordered': True, 'export_rows': True}])
            combined = complete_export(audited['weights'], 4)
            reference = [[r[0], r[1], r[2]] for r in combined]
            manual = [[r[0], r[1], r[3]] for r in combined]
            execute(set_db, name + '-actual-original-SET',
                    commands=[producer['baseline_build']['ddl'], producer['original_update_query']])
            query = ('MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN a.id AS sourceId,b.id AS targetId,k.`'
                     + producer['original_property'] + '` AS weight ORDER BY sourceId,targetId')
            original = execute(set_db, name + '-actual-original-export', [{
                'id': 'weights', 'cypher': query, 'ordered': True, 'export_rows': True}])
            actual = complete_export(original['weights'], 3)
            row.update(compare_three_weight_domains(manual, reference, actual, expected_edges))
            row.update(manual_export_rows=len(manual), reference_export_rows=len(reference),
                       actual_set_export_rows=len(actual),
                       original_update_sha256=producer['original_update_sha256'],
                       normalized_source_sha256=producer['source_sha256'])
            save()
        report['status'] = 'passed' if all(r['status'] == 'passed' for r in report['pipelines'].values()) else 'failed'
    except Exception as error:
        report['status'], report['error'] = 'unknown', str(error)
    finally:
        report['source_unchanged'] = runtime.snapshot(source_database) == source_before
        report['manual_performance_database_unchanged'] = runtime.snapshot(manual_database) == manual_before
        try:
            guard.verify(full=True)
            report['engine_unchanged'] = True
        except RuntimeError as error:
            report['engine_unchanged'], report['engine_error'] = False, str(error)
        if not all(report[key] for key in ('source_unchanged', 'manual_performance_database_unchanged', 'engine_unchanged')):
            report['status'] = 'invalidated'
        save()
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manual-database', required=True)
    parser.add_argument('--database', required=True)
    parser.add_argument('--build-status', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--runner', default='build/examples/cpp/benchmark_index_queries')
    parser.add_argument('--expected-edges', type=int, required=True)
    parser.add_argument('--timeout', type=int, default=300)
    args = parser.parse_args(argv)
    report = audit(args.manual_database, args.database, args.build_status, args.output,
                   runner=args.runner, expected_edges=args.expected_edges, timeout=args.timeout)
    print(json.dumps({'status': report['status'], 'elapsed_seconds': report['elapsed_seconds'],
                      'pipelines': {k: v['status'] for k, v in report['pipelines'].items()}}))
    return 0 if report['status'] == 'passed' else 2


if __name__ == '__main__':
    raise SystemExit(main())
