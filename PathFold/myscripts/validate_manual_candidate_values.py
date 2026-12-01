#!/usr/bin/env python3
"""Build original manual and automatic views on separate tiny fixture copies.

Compare complete materialized typed-key/value exports using coverage recipes.
This checks executed builds, not just source binding, and never opens SF1.
Unknown or failed builds and empty source groups cannot pass. Findings apply
only to the supplied fixture; they are not an SF1 or universal equivalence proof.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path

import yaml

if __package__:
    from . import measure_index_runtime as runtime
    from .audit_manual_candidate_coverage import digest, unwrap_fill
    from .export_index_fill_document import render_candidate, schema_commands
    from .index_candidate_coverage_fixture import comprehensive_fixture, literal
    from .manual_index_catalog import dependency_closure, make_catalog
    from .measure_index_pipeline import Unqualified, complete_export, successful_rows
    from .rewrite_index_query import ident
    from .index_native_presence import presence_condition
else:
    import measure_index_runtime as runtime
    from audit_manual_candidate_coverage import digest, unwrap_fill
    from export_index_fill_document import render_candidate, schema_commands
    from index_candidate_coverage_fixture import comprehensive_fixture, literal
    from manual_index_catalog import dependency_closure, make_catalog
    from measure_index_pipeline import Unqualified, complete_export, successful_rows
    from rewrite_index_query import ident
    from index_native_presence import presence_condition


def export_query(unit, recipe, *, branches=None):
    """Read typed identities and all original manual columns in fixed order."""
    domains = [key['labels'] for key in recipe['keys']]
    patterns = ['(' + name + ''.join(':' + ident(label) for label in labels) + ')'
                for name, labels in zip(('a', 'b'), domains)]
    carrier = recipe['carrier']['kind']
    if carrier == 'vertex':
        match, holder = 'MATCH ' + patterns[0], 'a'
    else:
        relationships = sorted({b['target'] for b in branches}) if branches and carrier == 'derived_edge' else [unit['table']]
        match, holder = 'MATCH ' + patterns[0] + '-[r:' + '|'.join(map(ident, relationships)) + ']->' + patterns[1], 'r'
    projections = []
    for i, name in enumerate(('a', 'b')[:len(domains)]):
        projections.extend(['label(' + name + ') AS key_' + str(i) + '_label',
                            name + '.id AS key_' + str(i) + '_id'])
    for i, column in enumerate(recipe['columns']):
        if branches is None:
            value = holder + '.' + ident(column['manual_column'])
        else:
            names = {tuple(branch['value_columns']) for branch in branches}
            presence = {branch['presence_column'] for branch in branches}
            if len(names) != 1 or len(presence) != 1:
                raise ValueError('Automatic typed branches do not share one physical value layout')
            value = holder + '.' + ident(next(iter(names))[column['automatic_column_index']])
            present = next(iter(presence))
            if present or branches[0].get('presence_count_column'):
                default = column.get('manual_default_cypher')
                if default is None:
                    default = literal(column.get('manual_default_value'))
                # Presence false means no group. A present stored NULL is
                # retained and must never be silently converted to DEFAULT.
                accepted = presence_condition({'presence_property': present,
                    'presence_count_property': branches[0].get('presence_count_column'),
                    'presence_proof': branches[0].get('presence_proof')}, holder)
                value = 'CASE WHEN ' + accepted + ' THEN ' + value + ' ELSE ' + default + ' END'
        projections.append(value + ' AS value_' + str(i))
    return match + ' RETURN ' + ','.join(projections)


def compare_exports(manual, automatic, recipe, *, manual_source_rows, automatic_source_rows):
    arity = 2 * len(recipe['keys']) + len(recipe['columns'])
    left, right = complete_export(manual, arity), complete_export(automatic, arity)
    if not left or not right or not manual_source_rows or not automatic_source_rows:
        return {'status': 'unknown', 'reason': 'Both materialized exports and both computation sources must be nonempty',
                'manual_rows': len(left), 'automatic_rows': len(right)}
    key_arity = 2 * len(recipe['keys'])
    if any(not isinstance(record.get('types'), list) or len(record['types']) != arity
           or any(isinstance(t, bool) or not isinstance(t, int) for t in record['types'])
           for record in (manual, automatic)):
        return {'status': 'unknown', 'reason': 'Complete scalar type schemas are required for typed value validation'}
    for rows in (left, right):
        for row in rows:
            for i, key in enumerate(recipe['keys']):
                if row[2 * i] not in key['labels'] or isinstance(row[2 * i + 1], bool) or not isinstance(row[2 * i + 1], int):
                    return {'status': 'failed', 'reason': 'Malformed typed graph identity'}
    key_counts = [Counter(tuple(row[:key_arity]) for row in rows) for rows in (left, right)]
    left_bag = Counter(json.dumps(row, separators=(',', ':'), allow_nan=False) for row in left)
    right_bag = Counter(json.dumps(row, separators=(',', ':'), allow_nan=False) for row in right)
    missing, extra = left_bag - right_bag, right_bag - left_bag
    duplicates = [sum(count - 1 for count in inventory.values() if count > 1) for inventory in key_counts]
    types_equal = manual.get('types') == automatic.get('types')
    nondefault = sum(any(value != column.get('manual_default_value')
                         for value, column in zip(row[key_arity:], recipe['columns'])) for row in left)
    if not recipe['columns']:
        nondefault = len(left)
    return {'status': 'passed' if not missing and not extra and types_equal and not any(duplicates) and nondefault else 'failed',
        'manual_rows': len(left), 'automatic_rows': len(right),
        'manual_source_rows': manual_source_rows, 'automatic_source_rows': automatic_source_rows,
        'manual_nondefault_rows': nondefault, 'result_types_equal': types_equal,
        'manual_types': manual.get('types'), 'automatic_types': automatic.get('types'),
        'manual_duplicate_typed_keys': duplicates[0], 'automatic_duplicate_typed_keys': duplicates[1],
        'missing_rows': sum(missing.values()), 'extra_rows': sum(extra.values()),
        'missing_examples': [{'row': json.loads(row), 'count': count} for row, count in list(missing.items())[:20]],
        'extra_examples': [{'row': json.loads(row), 'count': count} for row, count in list(extra.items())[:20]],
        'manual_export_sha256': digest(sorted(left_bag.items())),
        'automatic_export_sha256': digest(sorted(right_bag.items())),
        'comparison': 'Exact scalar types and complete typed-key row multisets; present NULL is preserved, absent scalar groups use the explicit manual default',
        'scope': 'Only this nonempty synthetic fixture. Does not establish SF1 correctness, performance or universal equivalence.'}


def validate_values(enumeration, coverage, fixture, output, *, runner, manual=None, timeout=90, max_rows=10000):
    manual = manual or make_catalog()
    output = Path(output).resolve()
    if output.exists():
        raise ValueError('Validation output must be new; do not reuse a populated fixture')
    if coverage['inputs']['enumeration_sha256'] != digest(enumeration):
        raise ValueError('Coverage recipes refer to another automatic enumeration')
    if coverage['inputs']['manual_catalog_sha256'] != digest(manual):
        raise ValueError('Coverage recipes refer to another original manual catalog')
    output.mkdir(parents=True)
    guard = runtime.EngineGuard(Path(runner))
    schema = yaml.safe_load(Path(enumeration['input']['schema']).read_text())
    primary = {row['type_name']: row['primary_keys'][0] for row in schema['schema']['vertex_types']}
    units, candidates = {r['id']: r for r in manual['candidates']}, {r['id']: r for r in enumeration['candidates']}
    report = {'format': 'manual_candidate_materialized_values_v1', 'status': 'running', 'rows': [],
        'dataset': 'synthetic_tiny_fixture', 'fixture_sha256': digest(fixture),
        'engine_fingerprint': guard.digest, 'coverage_sha256': digest(coverage),
        'scope': fixture['scope'], 'requested_features': fixture.get('features', {}), 'fixture_checks': [],
        'fixture_observations': [],
        'raw_runs': [], 'performance_measured': False, 'sf1_accessed': False}
    runtime.dump(output / 'fixture.json', fixture)
    runtime.dump(output / 'coverage-input.json', coverage)

    def save():
        runtime.dump(output / 'report.json', report)

    def run(database, stem, *, commands=(), queries=()):
        raw = output / 'raw'
        raw.mkdir(exist_ok=True)
        evidence = {'stem': stem, 'database': str(database), 'input': str(raw / (stem + '-input.json')),
                    'output': str(raw / (stem + '-output.json')), 'log': str(raw / (stem + '.log')), 'status': 'running'}
        report['raw_runs'].append(evidence)
        save()
        result = runtime.run_batch(Path(runner), database, list(queries), raw, stem, commands=commands,
            runs=1, warmup=0, max_rows=max_rows, timeout=timeout, guard=guard, resume=False)
        evidence.update(process_status=result['process_status'], complete=result.get('complete', False))
        try:
            returned = successful_rows(result, [q['id'] for q in queries])
        except Unqualified as error:
            evidence.update(status=error.status, reason=str(error))
            save()
            raise
        evidence['status'] = 'passed'
        save()
        return returned

    source = output / 'fixture-source'
    source.mkdir()
    (source / '.index-runtime-sandbox').write_text('owned synthetic coverage fixture')
    source_before = None
    try:
        run(source, 'fixture-setup', commands=schema_commands(schema, []) + fixture['commands'])
        checks = run(source, 'fixture-constraints', queries=[{**q, 'ordered': False, 'export_rows': True} for q in fixture.get('checks', [])])
        for expected in fixture.get('checks', []):
            result = checks[expected['id']]
            check = {'id': expected['id'], 'status': 'passed' if result.get('rows') == expected['expected_rows'] else 'failed',
                     'actual_rows': result.get('rows'), 'expected_rows': expected['expected_rows']}
            report['fixture_checks'].append(check)
        if any(q['status'] != 'passed' for q in report['fixture_checks']):
            raise Unqualified('Fixture violates its declared structural preconditions', status='failed')
        observed = run(source, 'fixture-observations', queries=[{**q, 'ordered': False, 'export_rows': True}
                       for q in fixture.get('observations', [])])
        for expected in fixture.get('observations', []):
            actual = observed[expected['id']].get('rows')
            report['fixture_observations'].append({'id': expected['id'], 'meaning': expected['meaning'],
                'status': 'exercised' if actual == expected['expected_rows'] else 'not_exercised_as_requested',
                'expected_rows': expected['expected_rows'], 'actual_rows': actual})
        source_before = runtime.snapshot(source)
        manual_db, automatic_db = output / 'manual', output / 'automatic'
        runtime.clone_owned_database(source, manual_db, 'original manual builds only')
        runtime.clone_owned_database(source, automatic_db, 'automatic builds only')
        manual_builds, auto_builds, branches = {}, {}, {}
        for cid in dependency_closure(manual, list(units)):
            unit = units[cid]
            if any(manual_builds[d]['status'] != 'passed' for d in unit['build_dependencies']):
                manual_builds[cid] = {'status': 'unknown', 'reason': 'A retained build dependency failed'}
                continue
            try:
                result = run(manual_db, 'manual-build-' + cid,
                    commands=unit['schema_statements'] + [unit['build_statement']],
                    queries=[{'id': 'source', 'cypher': unwrap_fill(unit)}])
                manual_builds[cid] = {'status': 'passed', 'source_rows': result['source']['samples'][0]['row_count']}
            except Unqualified as error:
                manual_builds[cid] = {'status': error.status, 'reason': str(error)}
        report['manual_builds'] = manual_builds
        for row in coverage['rows']:
            result_row = {'manual_id': row['manual_id'], 'status': 'unknown',
                          'definition_status': row['definition_exists']}
            report['rows'].append(result_row)
            if not row['matches']:
                result_row['reason'] = 'No audited complete comparison recipe'
                continue
            match = row['matches'][0]
            cid, recipe = match['automatic_id'], match['comparison_recipe']
            candidate = candidates[cid]
            result_row.update(automatic_id=cid, comparison_recipe=recipe,
                              structural_conditions=match['conditions'])
            if cid not in auto_builds:
                try:
                    branches[cid] = render_candidate(candidate, primary)
                    commands, seen = [], set()
                    for branch in branches[cid]:
                        for ddl in branch['ddl']:
                            if ddl not in seen:
                                commands.append(ddl)
                                seen.add(ddl)
                        commands.append(branch['fill'])
                    built = run(automatic_db, 'automatic-build-' + cid, commands=commands,
                                queries=[{'id': 'source', 'cypher': candidate['source_query']}])
                    auto_builds[cid] = {'status': 'passed', 'source_rows': built['source']['samples'][0]['row_count']}
                except (Unqualified, ValueError) as error:
                    auto_builds[cid] = {'status': getattr(error, 'status', 'unknown'), 'reason': str(error)}
            result_row['manual_build'] = manual_builds[row['manual_id']]
            result_row['automatic_build'] = auto_builds[cid]
            if result_row['manual_build']['status'] != 'passed' or auto_builds[cid]['status'] != 'passed':
                result_row['reason'] = 'Both physical builds must complete before value comparison'
                continue
            try:
                exports = {}
                for arm, database, layout in [('manual', manual_db, None), ('automatic', automatic_db, branches[cid])]:
                    sql = export_query(units[row['manual_id']], recipe, branches=layout)
                    result_row[arm + '_export_query'] = sql
                    exports[arm] = run(database, arm + '-values-' + row['manual_id'],
                        queries=[{'id': 'values', 'cypher': sql, 'ordered': False, 'export_rows': True}])['values']
                result_row.update(compare_exports(exports['manual'], exports['automatic'], recipe,
                    manual_source_rows=manual_builds[row['manual_id']]['source_rows'],
                    automatic_source_rows=auto_builds[cid]['source_rows']))
            except Unqualified as error:
                result_row.update(status=error.status, reason=str(error))
            save()
        report.update(status='finished', automatic_builds=auto_builds,
                      counts=dict(Counter(row['status'] for row in report['rows'])))
    except BaseException as error:
        report.update(status='interrupted', error=str(error))
        raise
    finally:
        report['fixture_source_unchanged_after_creation'] = source_before is not None and runtime.snapshot(source) == source_before
        try:
            guard.verify(full=True)
            report['engine_unchanged'] = True
        except RuntimeError as error:
            report.update(engine_unchanged=False, engine_error=str(error), status='invalidated')
        if source_before is not None and not report['fixture_source_unchanged_after_creation']:
            report['status'] = 'invalidated'
        if report['status'] == 'invalidated':
            for row in report['rows']:
                row.update(prior_status=row['status'], status='invalidated')
        save()
    lines = ['# Small-graph acceptance of manual and automatic candidate materialized values', '', report['scope'], '',
             '| Manual unit | Automatic candidate | Status | Manual/automatic rows | Missing/extra rows |', '|---|---|---|---|---|']
    for row in report['rows']:
        lines.append('| ' + ' | '.join([row['manual_id'], row.get('automatic_id', '—'), row['status'],
            str(row.get('manual_rows', '?')) + '/' + str(row.get('automatic_rows', '?')),
            str(row.get('missing_rows', '?')) + '/' + str(row.get('extra_rows', '?'))]) + ' |')
    lines += ['', 'Valid only for the actual independent builds on the current synthetic small graph; SF1 was not run and performance was not measured.', '']
    for observation in report['fixture_observations']:
        if observation['status'] != 'exercised':
            lines.append('Not actually covered: ' + observation['id'] + ': requested ' + json.dumps(observation['expected_rows']) +
                         ', actual ' + json.dumps(observation['actual_rows']) + '.')
    (output / 'report.md').write_text('\n'.join(lines))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enumeration', required=True, type=Path)
    parser.add_argument('--audit', required=True, type=Path)
    parser.add_argument('--manual-catalog', type=Path)
    parser.add_argument('--fixture', type=Path, help='JSON commands/checks; defaults to the explicit adversarial example fixture')
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--runner', type=Path, default=Path(__file__).resolve().parents[1] / 'build/examples/cpp/benchmark_index_queries')
    parser.add_argument('--timeout', type=float, default=90)
    args = parser.parse_args(argv)
    enumeration, coverage = json.loads(args.enumeration.read_text()), json.loads(args.audit.read_text())
    manual = json.loads(args.manual_catalog.read_text()) if args.manual_catalog else make_catalog()
    fixture = json.loads(args.fixture.read_text()) if args.fixture else comprehensive_fixture()
    result = validate_values(enumeration, coverage, fixture, args.output,
                            runner=args.runner, manual=manual, timeout=args.timeout)
    print(json.dumps({'status': result['status'], 'counts': result.get('counts'), 'report': str(args.output / 'report.json')}, indent=2))
    return 0 if result['status'] == 'finished' and result.get('counts') == {'passed': len(manual['candidates'])} else 2


if __name__ == '__main__':
    raise SystemExit(main())
