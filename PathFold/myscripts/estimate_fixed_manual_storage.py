#!/usr/bin/env python3
"""Estimate the fixed ORIGINAL manual deployment after automatic selection.

This independent comparison input plans the catalog's own FILL source queries
against temporary metadata. It does not read automatic candidates or choose a
manual subset, and it never executes DDL, FILL, or database queries.
"""
from __future__ import annotations

import argparse
import copy
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import re

if __package__:
    from .estimate_bi_index_costs import (KEY_BYTES, RECORD_OVERHEAD_BYTES, STRING_BYTES,
        Statistics, dump, estimate_plan, run_probe, type_width, yaml_type)
    from .manual_index_catalog import dependency_closure, projection_columns, runtime_markers, statements, cypher_tokens
else:
    from estimate_bi_index_costs import (KEY_BYTES, RECORD_OVERHEAD_BYTES, STRING_BYTES,
        Statistics, dump, estimate_plan, run_probe, type_width, yaml_type)
    from manual_index_catalog import dependency_closure, projection_columns, runtime_markers, statements, cypher_tokens


IDENT = r'[A-Za-z_][A-Za-z_0-9]*'


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def verify_catalog_sources(catalog):
    if not catalog.get('template_root'):
        return {'status': 'catalog_snapshot_only', 'files_verified': 0}
    root = Path(catalog['template_root'])
    for relative, expected in catalog.get('source_files', {}).items():
        path = root / relative
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError('Original manual source fingerprint changed: ' + relative)
    return {'status': 'verified_current_source_files', 'files_verified': len(catalog.get('source_files', {}))}


def unique_projected_keys(source, key_count):
    """Only obvious DISTINCT keys or a group with exactly the projected keys."""
    tokens = list(cypher_tokens(source))
    positions = [i for i, (kind, token) in enumerate(tokens) if kind == 'word' and token.upper() == 'RETURN']
    if not positions:
        return False
    projection = ''.join(token for _, token in tokens[positions[-1] + 1:]).strip()
    distinct = bool(re.match(r'DISTINCT\b', projection, re.I))
    projection = re.sub(r'^DISTINCT\s+', '', projection, flags=re.I)
    columns = projection_columns(projection)
    if len(columns) < key_count or not all(re.fullmatch(IDENT + r'\.' + IDENT, c.strip()) for c in columns[:key_count]):
        return False
    if distinct and len(columns) == key_count:
        return True

    def single_aggregate(expression):
        ts = [(kind, token) for kind, token in cypher_tokens(expression) if kind not in ('space', 'comment')]
        if len(ts) < 3 or ts[0][0] != 'word' or ts[0][1].upper() not in ('COUNT', 'SUM', 'MIN', 'MAX', 'AVG', 'COLLECT') or ts[1][1] != '(':
            return False
        depth = 0
        for i, (_, token) in enumerate(ts[1:], 1):
            depth += (token == '(') - (token == ')')
            if depth == 0:
                suffix = ts[i + 1:]
                return not suffix or (len(suffix) == 2 and suffix[0][1].upper() == 'AS' and suffix[1][0] == 'word')
        return False

    return len(columns) > key_count and all(single_aggregate(c) for c in columns[key_count:])


def property_declaration(text):
    match = re.fullmatch(r'(' + IDENT + r')\s+(' + IDENT + r')(?:\s+DEFAULT\s+(.+))?', text.strip(), re.I | re.S)
    if not match:
        raise ValueError('Unsupported manual property declaration: ' + text)
    name, typ, default = match.groups()
    typ = typ.upper()
    yaml_type(typ)
    return {'name': name, 'type': typ, 'default': default}


def prepare_catalog(catalog, raw_schema):
    """Resolve original native carriers; reject ambiguous or overlapping units."""
    schema = copy.deepcopy(raw_schema)
    vertices = {v['type_name']: v for v in schema['schema']['vertex_types']}
    edges = {e['type_name']: e for e in schema['schema']['edge_types']}
    original_edges = set(edges)
    units = {unit['id']: unit for unit in catalog['candidates']}
    if len(units) != len(catalog['candidates']):
        raise ValueError('Duplicate manual build unit ID')
    order = dependency_closure(catalog, list(units))
    properties, seen_ddl, occupied = {}, set(), set()
    next_edge = max((e['type_id'] for e in edges.values()), default=-1) + 1

    def add_property(table, declaration):
        carrier = vertices.get(table, edges.get(table))
        if carrier is None:
            raise ValueError('Unknown original property carrier: ' + table)
        key = table, declaration['name']
        if key in properties and properties[key] != declaration:
            raise ValueError('Conflicting original property declaration: ' + '.'.join(key))
        existing = [p for p in carrier.get('properties', []) if p['property_name'] == declaration['name']]
        if existing:
            raise ValueError('Manual field already exists in input schema; incremental storage is ambiguous: ' + '.'.join(key))
        carrier.setdefault('properties', []).append({
            'property_id': max((p['property_id'] for p in carrier.get('properties', [])), default=-1) + 1,
            'property_name': declaration['name'], 'property_type': yaml_type(declaration['type'])})
        properties[key] = declaration

    for cid in order:
        for sql in units[cid]['schema_statements']:
            if sql in seen_ddl:
                continue
            seen_ddl.add(sql)
            alter = re.fullmatch(r'ALTER\s+TABLE\s+(' + IDENT + r')\s+ADD\s+(?:IF\s+NOT\s+EXISTS\s+)?(.+)', sql.strip().rstrip(';'), re.I | re.S)
            create = re.fullmatch(r'CREATE\s+REL\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(' + IDENT + r')\s*\((.*)\)', sql.strip().rstrip(';'), re.I | re.S)
            if alter:
                add_property(alter[1], property_declaration(alter[2]))
            elif create:
                table = create[1]
                if table in vertices or table in edges:
                    raise ValueError('Manual derived relation already exists in input schema: ' + table)
                pairs, fields = [], []
                for item in create[2].split(','):
                    pair = re.fullmatch(r'\s*FROM\s+(' + IDENT + r')\s+TO\s+(' + IDENT + r')\s*', item, re.I)
                    if pair:
                        if pair[1] not in vertices or pair[2] not in vertices:
                            raise ValueError('Unknown derived relation endpoint type')
                        pairs.append({'source_vertex': pair[1], 'destination_vertex': pair[2], 'relation': 'MANY_TO_MANY'})
                    else:
                        fields.append(property_declaration(item))
                if not pairs or len({(p['source_vertex'], p['destination_vertex']) for p in pairs}) != len(pairs):
                    raise ValueError('Derived relation needs distinct typed endpoint pairs')
                carrier = {'type_name': table, 'type_id': next_edge, 'properties': [], 'vertex_type_pair_relations': pairs}
                next_edge += 1
                edges[table] = carrier
                schema['schema']['edge_types'].append(carrier)
                for field in fields:
                    add_property(table, field)
            else:
                raise ValueError('Unsupported original schema statement: ' + sql)

    specs = {}
    for cid in order:
        unit = units[cid]
        parsed = statements(unit['build_statement'])
        if len(parsed) != 1 or runtime_markers(parsed[0]):
            raise ValueError('Each manual unit must contain one parameter-independent FILL: ' + cid)
        fill = re.fullmatch(r'FILL\s+(' + IDENT + r')\s*\(([^)]*)\)\s+FROM\s*\((.*)\)\s*', parsed[0], re.I | re.S)
        if not fill or fill[1] != unit['table']:
            raise ValueError('Manual FILL target does not match catalog: ' + cid)
        names = [name.strip() for name in fill[2].split(',') if name.strip()]
        if names != unit['properties']:
            raise ValueError('Manual FILL properties do not match catalog: ' + cid)
        table = unit['table']
        if table in vertices:
            kind, domains, pairs = 'vertex', [[table]], []
        elif table in edges:
            kind = 'edge' if table in original_edges else 'derived_edge'
            pairs = edges[table]['vertex_type_pair_relations']
            domains = [sorted({p[field] for p in pairs}) for field in ('source_vertex', 'destination_vertex')]
        else:
            raise ValueError('Unknown manual FILL carrier: ' + table)
        if kind == 'derived_edge':
            if names:
                raise ValueError('Original derived FILL must supply keys then all declared columns')
            names = [p['property_name'] for p in edges[table]['properties']]
            targets = [(table, '*')]
        else:
            targets = [(table, name) for name in names]
        if any(target in occupied for target in targets):
            raise ValueError('Manual units overlap physical columns or relations: ' + cid)
        occupied.update(targets)
        specs[cid] = {'id': cid, 'table': table, 'kind': kind, 'key_domains': domains,
            'typed_pairs': pairs, 'columns': [properties[table, name] for name in names],
            'source_query': fill[3].strip(), 'build_dependencies': list(unit['build_dependencies']),
            'source_sha256': hashlib.sha256(fill[3].strip().encode()).hexdigest(),
            'definition_sha256': unit.get('definition_sha256'), 'origins': unit.get('origins', [])}
        specs[cid]['unique_source_keys'] = unique_projected_keys(specs[cid]['source_query'], len(domains))
    relation_providers = {spec['table']: cid for cid, spec in specs.items() if spec['kind'] == 'derived_edge'}
    property_providers = {}
    for cid, spec in specs.items():
        for column in spec['columns']:
            property_providers.setdefault(column['name'], set()).add(cid)
    for cid, spec in specs.items():
        closure = set(dependency_closure(catalog, spec['build_dependencies']))
        lexical = [token for kind, token in cypher_tokens(spec['source_query']) if kind not in ('space', 'comment')]
        references = set()
        for previous, token in zip(lexical, lexical[1:]):
            if previous in (':', '|') and token in relation_providers:
                references.add(relation_providers[token])
            if previous == '.' and token in property_providers:
                references.update(property_providers[token])
        if references - closure:
            raise ValueError('Original source has undeclared materialization dependencies: ' + cid + ': ' + ', '.join(sorted(references - closure)))
    return schema, specs, order


def exact_recursive_empty_batch(spec, plan, statistics):
    """Recognize the existing VariadicRelBuildOpr's predicate-free shape.

    This is a physical operator/layout rule, independent of table names and
    manual candidate IDs. Other scalar-key FILLs retain the growing-CSR prior.
    """
    if spec['kind'] != 'derived_edge' or spec['columns']:
        return False
    node = plan.get('operators', {})
    for operator in ('DISTINCT', 'PROJECTION', 'GET_V', 'RECURSIVE_EXTEND', 'SCAN_NODE_TABLE'):
        if node.get('type') != operator:
            return False
        children = node.get('children', [])
        if operator == 'SCAN_NODE_TABLE':
            if children: return False
        elif len(children) != 1:
            return False
        else:
            node = children[0]
    from myscripts.rewrite_index_query import query_stages
    source = spec['source_query']
    if re.search(r'\b(WHERE|OPTIONAL|SHORTEST|WSHORTEST|TRAIL|ACYCLIC)\b', source, re.I):
        return False
    stages = query_stages(source)
    if len(stages) != 1 or not stages[0]['distinct'] or len(stages[0]['items']) != 2:
        return False
    props = statistics.get('selection_statistics', {}).get('properties', {})
    types = []
    for item, labels in zip(stages[0]['items'], spec['key_domains']):
        match = re.fullmatch(IDENT + r'\.(' + IDENT + ')', item['expression'].replace('`', '').strip())
        if not match or any(props.get(label, {}).get(match[1], {}).get('source') != 'declared_primary_key' for label in labels):
            return False
    columns = plan.get('columns', [])
    return len(columns) == 2 and columns[0]['type'] == columns[1]['type']


def storage_estimate(spec, source_rows, statistics, *, exact_empty_batch=False):
    """Same explicit width prior as automatic, with no invented presence field."""
    stats = Statistics(statistics)
    source_rows = int(source_rows)
    if source_rows < 0:
        raise ValueError('Negative original source row estimate')
    domain = math.prod(stats.domain(labels) for labels in spec['key_domains'])
    rows = min(source_rows, domain) if spec['unique_source_keys'] else source_rows
    values = sum(type_width(column['type']) for column in spec['columns'])
    nulls = (len(spec['columns']) + 7) // 8
    kind = spec['kind']
    if kind == 'vertex':
        records, width = domain, values + nulls
        rows = min(rows, records)
    elif kind == 'edge':
        pairs = spec['typed_pairs']
        expected = {(spec['table'], p['source_vertex'], p['destination_vertex']) for p in pairs}
        if not expected <= stats.edges.keys():
            raise ValueError('Existing manual edge carrier statistics are missing')
        records = sum(stats.edges[key] for key in expected)
        rows, width = min(rows, records), values + nulls
    else:
        # FILL keys identify stored endpoint pairs. Empty source groups are not
        # persisted edges; derived records retain both typed keys and overhead.
        records, width = rows, len(spec['key_domains']) * KEY_BYTES + values + nulls + RECORD_OVERHEAD_BYTES
    result = {'estimated_source_rows': source_rows, 'estimated_materialized_rows': rows,
        'storage_records': records, 'bytes_per_record': width, 'estimated_bytes': max(1, records * width),
        'layout': 'original_native_' + kind, 'value_columns': [column['name'] for column in spec['columns']],
        'group_domain_cap_applied': spec['unique_source_keys'],
        'row_width_assumptions': {'typed_key_bytes': KEY_BYTES, 'string_average_bytes': STRING_BYTES,
            'derived_record_overhead_bytes': RECORD_OVERHEAD_BYTES, 'value_bytes': values,
            'null_bitmap_bytes': nulls, 'dense_presence_bytes': 0},
        'not_included': ['allocator_alignment', 'compression', 'implementation_specific_access_structure']}
    if stats.selection_statistics.get('version') == 1:
        from myscripts.index_native_storage_model import storage_bytes
        physical=storage_bytes(kind,spec['key_domains'],spec['columns'],rows,stats,
            relationship=spec['table'],pairs=[(p['source_vertex'],p['destination_vertex']) for p in spec['typed_pairs']] if kind!='vertex' else None,
            exact_empty_batch=exact_empty_batch)
        result.update(estimated_bytes=physical['estimated_bytes'],physical_estimate=physical,
                      not_included=['Degree skew and projected STRING-length distribution beyond supplied statistics'])
    return result


def install_derived_statistics(spec, size, schema, statistics):
    """Make a dependency's estimated rows available before planning its users."""
    if spec['kind'] != 'derived_edge':
        return
    counts = Statistics(statistics).vertices
    pairs = spec['typed_pairs']
    weights = [counts[p['source_vertex']] * counts[p['destination_vertex']] for p in pairs]
    total, rows = sum(weights), size['estimated_materialized_rows']
    if not total and rows:
        raise ValueError('Positive original materialization on empty key domains')
    exact = [Fraction(rows * weight, total) if total else Fraction() for weight in weights]
    allocated = [x.numerator // x.denominator for x in exact]
    for index in sorted(range(len(pairs)), key=lambda i: (-(exact[i] - allocated[i]), i))[:rows - sum(allocated)]:
        allocated[index] += 1
    target = next(e for e in schema['schema']['edge_types'] if e['type_name'] == spec['table'])
    statistics['edge_type_statistics'].append({'type_name': spec['table'], 'type_id': target['type_id'],
        'vertex_type_pair_statistics': [{'source_vertex': p['source_vertex'],
            'destination_vertex': p['destination_vertex'], 'count': allocated[i]} for i, p in enumerate(pairs)]})
    statistics['total_edge_count'] = sum(p['count'] for e in statistics['edge_type_statistics']
                                         for p in e['vertex_type_pair_statistics'])


def estimate_fixed(catalog, schema_path, statistics_path, probe, output, *, budgets=(), reuse=False, timeout=300):
    import yaml
    directory = Path(output)
    directory.mkdir(parents=True, exist_ok=True)
    source_integrity = verify_catalog_sources(catalog)
    raw_schema = yaml.safe_load(Path(schema_path).read_text())
    statistics = json.loads(Path(statistics_path).read_text())
    schema, specs, order = prepare_catalog(catalog, raw_schema)
    sp = directory / 'original-manual-schema.yaml'
    sp.write_text(yaml.safe_dump(schema, sort_keys=False))
    pending, storage, source_estimates, failures, layers = set(order), {}, {}, {}, []
    while pending:
        ready = [cid for cid in order if cid in pending and not (set(specs[cid]['build_dependencies']) & pending)]
        if not ready:
            raise ValueError('Unresolved original manual dependency cycle')
        active = []
        for cid in ready:
            unavailable = set(specs[cid]['build_dependencies']) - storage.keys()
            if unavailable:
                failures[cid] = 'Original build dependency cost/cardinality unknown: ' + ', '.join(sorted(unavailable))
            else:
                active.append(cid)
        index = len(layers)
        st = directory / ('statistics-layer-' + str(index) + '.json')
        dump(st, statistics)
        job = {'schema': str(sp.resolve()), 'stats_path': str(st.resolve()),
            'queries': [{'id': cid, 'cypher': specs[cid]['source_query']} for cid in active]}
        raw = run_probe(probe, job, directory, 'source-layer-' + str(index), timeout, reuse) if active else {'queries': []}
        plans = {p['id']: p for p in raw.get('queries', [])}
        for cid in active:
            spec = specs[cid]
            try:
                plan = plans.get(cid, {})
                expected = len(spec['key_domains']) + len(spec['columns'])
                if plan.get('ok') and len(plan.get('columns', [])) != expected:
                    raise ValueError('Original FILL source column count does not match original carrier')
                source = estimate_plan(plan, spec['source_query'], Statistics(statistics))
                sample = statistics.get('selection_statistics', {}).get('source_cardinalities', {}).get(spec['source_sha256'])
                if sample:
                    source = dict(source, rows=sample['estimated_rows'], source_cardinality_sample=sample)
                size = storage_estimate(spec, source['rows'], statistics,
                    exact_empty_batch=exact_recursive_empty_batch(spec, plan, statistics))
                install_derived_statistics(spec, size, schema, statistics)
                source_estimates[cid], storage[cid] = source, size
            except (ValueError, KeyError, TypeError) as error:
                failures[cid] = str(error)
        layers.append({'unit_ids': ready, 'planned_ids': active, 'query_input_sha256': fingerprint(job)})
        pending.difference_update(ready)
    total = sum(row['estimated_bytes'] for row in storage.values()) if not failures else None
    comparison_budgets = set(budgets) | ({total} if total is not None else set())
    result = {'format': 'fixed_original_manual_storage_v1', 'comparison_only': True,
        'automatic_candidates_read': False, 'manual_subset_optimized': False,
        'fixed_candidate_ids': sorted(specs), 'fixed_candidate_count': len(specs),
        'catalog_sha256': fingerprint(catalog), 'original_source_file_sha256': catalog.get('source_files', {}),
        'source_integrity': source_integrity,
        'schema_sha256': hashlib.sha256(Path(schema_path).read_bytes()).hexdigest(),
        'statistics_sha256': hashlib.sha256(Path(statistics_path).read_bytes()).hexdigest(),
        'model_source_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'common_storage_model_sha256': hashlib.sha256(Path(__file__).with_name('estimate_bi_index_costs.py').read_bytes()).hexdigest(),
        'status': 'estimated' if total is not None else 'needs_storage_data',
        'fixed_set_estimated_bytes': total, 'unit': 'bytes', 'physical_backend': 'native_original',
        'storage': storage, 'source_estimates': source_estimates, 'specifications': specs,
        'unknown_storage': failures, 'dependency_layers': layers,
        'budgets': [{'budget_bytes': budget, 'fixed_set_bytes': total,
                     'status': 'unknown' if total is None else ('feasible' if total <= budget else 'infeasible'),
                     'selected_ids': sorted(specs) if total is not None and total <= budget else None}
                    for budget in sorted(comparison_budgets)],
        'budget_policy': 'Requested budgets plus the fixed original deployment threshold; infeasible budgets do not trigger subset optimization',
        'assumptions': [
            'The fixed set is every original catalog unit plus its retained dependency closure; each shared multi-column FILL is charged once.',
            'No automatic counterpart bytes, automatic candidate allowlist, or human subset optimization is used.',
            'All cardinalities are planned independently from original FILL source queries; source work is diagnostic build work, not query benefit.',
            'Dense original fields use the common scalar width and NULL bitmap priors but have no extra generated presence column.',
            'Derived storage uses the common typed key and record overhead priors; only a key-only DISTINCT or an explicit aggregate grouped exactly by projected keys receives a key-domain cap. Other source bags retain estimated rows.',
            'Multi-label dependency cardinalities are partitioned by typed key-domain products, an uncalibrated prior.',
            'Missing source/cardinality costs remain unknown and block the fixed-set budget threshold.',
            'Build and maintenance costs are excluded; this does not remove retained dependency storage.',
            'This is a modeled space threshold, not allocated file bytes or a full-query performance measurement.'],
        'validation': {'executes_database_queries': False, 'executes_ddl': False, 'changes_database': False}}
    dump(directory / 'fixed-original-manual-storage.json', result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', required=True)
    parser.add_argument('--schema', required=True)
    parser.add_argument('--statistics', required=True)
    parser.add_argument('--probe', default='build/examples/cpp/estimate_index_queries')
    parser.add_argument('--output', required=True)
    parser.add_argument('--budgets', default='0,1048576,4194304,16777216,67108864,134217728,268435456')
    parser.add_argument('--reuse', action='store_true')
    parser.add_argument('--timeout', type=int, default=300)
    args = parser.parse_args(argv)
    budgets = [int(value) for value in args.budgets.split(',')]
    if min(budgets, default=0) < 0:
        parser.error('Budgets must be nonnegative integer bytes')
    result = estimate_fixed(json.loads(Path(args.catalog).read_text()), args.schema, args.statistics,
        args.probe, args.output, budgets=budgets, reuse=args.reuse, timeout=args.timeout)
    print(json.dumps({key: result[key] for key in ('status', 'fixed_candidate_count', 'fixed_set_estimated_bytes', 'unknown_storage')}))
    return 0 if result['status'] == 'estimated' else 2


if __name__ == '__main__':
    raise SystemExit(main())
