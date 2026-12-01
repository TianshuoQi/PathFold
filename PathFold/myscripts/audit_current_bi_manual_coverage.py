#!/usr/bin/env python3
"""Audit CURRENT tests/inc/bi definitions after automatic candidate generation.

The manual files are an independent oracle only. This program never generates
or modifies an automatic candidate, query usage, price, or selected catalog.
"""
from __future__ import annotations

import argparse
import datetime
import json
from pathlib import Path
import re

import yaml

from myscripts.audit_manual_candidate_coverage import (
    Schema, audit_coverage, canonical, digest, parse_source, text_digest, unwrap_fill)
from myscripts.manual_index_catalog import statements, fill_target, schema_target
from myscripts.rewrite_index_query import decode, tokens


ROOT = Path(__file__).resolve().parents[1]


def current_catalog(schema_data, *, end_dates=(), root=ROOT):
    schema = Schema(schema_data)
    units, paths, index_statements = [], {}, 0
    for path in sorted((root / 'tests/inc/bi').glob('*/index.cypher')):
        relative = str(path.relative_to(root))
        paths[relative] = text_digest(path.read_text())
        commands = statements(path.read_text())
        declarations = {key: statement for statement in commands
                        if (key := schema_target(statement))}
        for ordinal, statement in enumerate(commands, 1):
            target = fill_target(statement)
            origin = 'FILL'
            original = statement
            if target is None:
                ts = tokens(statement)
                positions = [i for i, token in enumerate(ts)
                             if token['depth'] == 0 and token['text'].upper() == 'SET']
                if len(positions) != 1 or not any(token['text'].upper() in {'COUNT', 'MIN', 'MAX', 'SUM'}
                                                  for token in ts[:positions[0]]):
                    continue
                index = positions[0]
                tail = ts[index + 1:]
                if len(tail) < 5 or tail[1]['text'] != '.' or tail[3]['text'] != '=':
                    raise ValueError('Unsupported manual aggregate SET: ' + relative)
                binding, prop = decode(tail[0]['text']), decode(tail[2]['text'])
                source = statement[:ts[index]['begin']] + 'RETURN ' + binding + ', ' + statement[tail[4]['begin']:]
                parsed = parse_source(source, 1, schema)
                labels = parsed['nodes'][parsed['keys'][0]]
                if len(labels) != 1 or len(schema.primary[labels[0]]) != 1:
                    raise ValueError('Aggregate SET has no single typed primary-key domain')
                table = labels[0]
                target = table, (prop,)
                source = statement[:ts[index]['begin']] + 'RETURN ' + binding + '.' + schema.primary[table][0] + ', ' + statement[tail[4]['begin']:]
                statement = 'FILL ' + table + '(' + prop + ') FROM (' + source + ')'
                origin = 'SET_precomputation'
            else:
                index_statements += 1
            table, properties = target
            declaration_keys = [table + '.' + prop for prop in properties] if properties else [table]
            units.append({'id': path.parent.name + ':index.cypher:' + str(ordinal),
                          'file': relative, 'ordinal': ordinal, 'owners': [path.parent.name],
                          'table': table, 'properties': list(properties), 'build_statement': statement,
                          'schema_statements': [declarations[key] for key in declaration_keys],
                          'build_dependencies': [], 'origin_kind': origin,
                          'original_statement_sha256': text_digest(original)})
        parameter = path.parent / 'parameter.cypher'
        if not parameter.exists():
            continue
        fills = [(ordinal, statement) for ordinal, statement in enumerate(statements(parameter.read_text()), 1)
                 if fill_target(statement)]
        if not fills:
            continue
        paths[str(parameter.relative_to(root))] = text_digest(parameter.read_text())
        for end_date in end_dates:
            datetime.date.fromisoformat(end_date)
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', end_date):
                raise ValueError('Manual date template requires YYYY-MM-DD')
            for ordinal, statement in fills:
                table, properties = fill_target(statement)
                units.append({'id': path.parent.name + ':parameter.cypher:' + str(ordinal) + ':' + end_date,
                              'file': str(parameter.relative_to(root)), 'ordinal': ordinal,
                              'owners': [path.parent.name], 'table': table, 'properties': list(properties),
                              'build_statement': statement.replace('{}', end_date),
                              'schema_statements': [declarations[table + '.' + prop] for prop in properties],
                              'build_dependencies': [], 'origin_kind': 'parameter_Fill',
                              'parameter_contract': {'endDate': end_date + ' 00:00:00'},
                              'original_statement_sha256': text_digest(statement)})
    # Dependency names are resolved only inside the oracle. Prefer the owner's
    # own ROOT definition so BI15's bag contract remains distinct from DISTINCT.
    derived = [unit for unit in units if not unit['properties'] and unit['table'] not in schema.relations]
    for unit in units:
        names = {decode(token['text']) for token in tokens(unwrap_fill(unit))}
        for table in sorted({other['table'] for other in derived} & names):
            choices = [other for other in derived if other['table'] == table and other['id'] != unit['id']]
            choices.sort(key=lambda other: (not bool(set(other['owners']) & set(unit['owners'])), other['id']))
            if choices:
                unit['build_dependencies'].append(choices[0]['id'])
    groups = {}
    for unit in units:
        model = parse_source(unwrap_fill(unit), 1 if unit['table'] in schema.labels else 2, schema)
        normalized = canonical(model, schema)
        # No snapshot contracts here: bag and DISTINCT manual ROOT definitions
        # remain two inventory units even when a later proof relates their rows.
        key = digest([unit['table'], unit['properties'], normalized['graph'], normalized['values']])
        groups.setdefault(key, []).append(unit['id'])
    return {'format': 'current_tests_inc_bi_manual_oracle_v1', 'candidates': units,
            'source_files': paths, 'index_fill_statements': index_statements,
            'deduplicated_units': list(groups.values()),
            'manual_files_used_for_generation': False,
            'parameter_instances': list(end_dates)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enumeration', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--end-date', action='append', default=[], help='Explicit midnight manual-oracle date, YYYY-MM-DD')
    args = parser.parse_args(argv)
    enumeration = json.loads(args.enumeration.read_text())
    schema_data = yaml.safe_load(Path(enumeration['input']['schema']).read_text())
    manual = current_catalog(schema_data, end_dates=args.end_date)
    report = audit_coverage(manual, enumeration, schema_data)
    rows = {row['manual_id']: row for row in report['rows']}
    units = []
    for members in manual['deduplicated_units']:
        matches = [match for member in members for match in rows[member]['matches']
                   if match['evidence']['rule'] != 'exact_parsed_full_producer_counterpart']
        units.append({'manual_ids': members, 'definition_correspondence': bool(matches),
                      'automatic_ids': sorted({match['automatic_id'] for match in matches}),
                      'rules': sorted({match['evidence']['rule'] for match in matches})})
    report.update(current_manual_inventory={'source_files': manual['source_files'],
                  'index_fill_statements': manual['index_fill_statements'],
                  'distinct_units': len(units), 'corresponding_units': sum(u['definition_correspondence'] for u in units),
                  'units': units, 'parameter_instances': args.end_date},
                  definitions_are_not_execution_certificates=True)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / 'manual-oracle.json').write_text(json.dumps(manual, ensure_ascii=False, indent=2) + '\n')
    (args.output / 'coverage.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'manual_fill_statements': manual['index_fill_statements'],
                      'distinct_units': len(units), 'corresponding_units': sum(u['definition_correspondence'] for u in units),
                      'output': str(args.output)}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
