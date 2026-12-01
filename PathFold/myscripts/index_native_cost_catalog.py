"""Hypothetical native FILL metadata; never constructs a physical index.

The access paths are exactly those rendered by native_realizations. Property
indexes stay properties of their original carrier; they are not priced as a
scan of an unrelated tuple table. Derived edges receive explicit estimated
cardinalities. Estimates are model inputs, not observed counts.
"""
import copy
from fractions import Fraction

if __package__:
    from .estimate_bi_index_costs import yaml_type
    from .index_native_materialization import native_realizations, BACKEND
else:
    from estimate_bi_index_costs import yaml_type
    from index_native_materialization import native_realizations, BACKEND


def hypothetical_native_catalog(enumeration, schema, statistics, storage):
    # Only the edge-statistics list and total_edge_count change; share the
    # (large, read-only) remainder instead of copying every distribution.
    schema = copy.deepcopy(schema)
    statistics = dict(statistics)
    if 'edge_type_statistics' in statistics:
        statistics['edge_type_statistics'] = list(statistics['edge_type_statistics'])
    vertices = {v['type_name']: v for v in schema['schema']['vertex_types']}
    edges = {e['type_name']: e for e in schema['schema']['edge_types']}
    primary = {}
    for name, vertex in vertices.items():
        keys = vertex.get('primary_keys', [])
        if len(keys) != 1:
            continue
        props = [p for p in vertex.get('properties', []) if p['property_name'] == keys[0]]
        if len(props) != 1:
            continue
        typ = props[0]['property_type']
        if typ.get('primitive_type') == 'DT_SIGNED_INT64' or 'string' in typ:
            primary[name] = keys[0]
    native, accesses, builds, failures = native_realizations(enumeration, primary)
    declarations = {}
    next_edge = max((e['type_id'] for e in edges.values()), default=-1) + 1
    counts = {v['type_name']: v['count'] for v in statistics['vertex_type_statistics']}
    cardinalities = {}

    def add_property(carrier, name, typ):
        properties = carrier.setdefault('properties', [])
        existing = [p for p in properties if p['property_name'] == name]
        expected = yaml_type(typ)
        if existing:
            if existing[0]['property_type'] != expected:
                raise ValueError('Conflicting hypothetical property: ' + name)
            return
        properties.append({'property_id': max((p['property_id'] for p in properties), default=-1) + 1,
                           'property_name': name, 'property_type': expected})

    for candidate in native['candidates']:
        cid, original = candidate['id'], candidate['enumerated_candidate_id']
        if cid not in builds:
            continue
        if original not in storage:
            failures[cid] = 'Native storage/source cardinality estimate is missing'
            accesses.pop(cid, None)
            continue
        branches = builds[cid]['branches']
        kind = candidate['storage']['kind']
        # All branch validation precedes mutation of the shared virtual schema.
        try:
            if candidate.get('native_physical_realization') and (
                    storage[original].get('physical_source_query') != candidate['source_query'] or
                    storage[original].get('physical_definition_key') != candidate['physical_definition_key']):
                raise ValueError('Native physical source requires its own cardinality/storage estimate')
            derived_targets = [b['target'] for b in branches] if kind == 'derived_edge' else []
            if len(derived_targets) != len(set(derived_targets)):
                raise ValueError('Native typed branches collide in the derived edge namespace')
            for branch in branches:
                if len(branch['value_columns']) != len(candidate['columns']):
                    raise ValueError('Native branch value layout mismatch')
                if kind == 'vertex' and branch['target'] not in vertices:
                    raise ValueError('Unknown native vertex carrier')
                if kind == 'edge' and branch['target'] not in edges:
                    raise ValueError('Unknown native edge carrier')
                if kind == 'edge':
                    pairs = edges[branch['target']].get('vertex_type_pair_relations', [])
                    if len(pairs) != 1:
                        raise ValueError('Native edge property ALTER requires exactly one typed endpoint pair')
                    if (pairs[0]['source_vertex'], pairs[0]['destination_vertex']) != tuple(branch['labels']):
                        raise ValueError('Native edge carrier typed endpoints differ from the candidate')
                if kind == 'derived_edge' and branch['target'] in edges:
                    raise ValueError('Native derived edge namespace collision')
                for label in branch['labels']:
                    if label not in counts:
                        raise ValueError('Missing native key-domain statistics: ' + label)
                for column in candidate['columns']:
                    yaml_type(column['type'])
                names = list(branch['value_columns']) + ([branch['presence_column']]
                                                          if branch['presence_column'] else [])
                if len(names) != len(set(names)):
                    raise ValueError('Native value/presence property names collide')
                if kind != 'derived_edge':
                    existing_carrier = vertices[branch['target']] if kind == 'vertex' else edges[branch['target']]
                    if set(names) & {p['property_name'] for p in existing_carrier.get('properties', [])}:
                        raise ValueError('Native property namespace collision; existing values have no index provenance')
            rows = Fraction(str(storage[original]['estimated_materialized_rows']))
            if rows < 0 or rows.denominator != 1:
                raise ValueError('Materialized rows must be a nonnegative integer estimate')
        except (KeyError, ValueError, TypeError) as error:
            failures[cid] = str(error)
            accesses.pop(cid, None)
            continue
        weights = [1 for _ in branches]
        for index, branch in enumerate(branches):
            for label in branch['labels']:
                weights[index] *= counts[label]
        denominator = sum(weights)
        if not denominator and rows:
            failures[cid] = 'Positive materialized rows on empty native key domains'
            accesses.pop(cid, None)
            continue
        # Largest remainders retain the estimated total; no branch independently
        # receives the full multi-label row count. This is explicitly a prior.
        ideal = [rows * weight / denominator if denominator else Fraction() for weight in weights]
        partition = [value.numerator // value.denominator for value in ideal]
        remainder = int(rows) - sum(partition)
        for index in sorted(range(len(branches)), key=lambda i: (-(ideal[i] - partition[i]), i))[:remainder]:
            partition[index] += 1
        declared = []
        for index, branch in enumerate(branches):
            if kind == 'derived_edge':
                carrier = {'type_id': next_edge, 'type_name': branch['target'], 'properties': [],
                           'vertex_type_pair_relations': [{'source_vertex': branch['labels'][0],
                               'destination_vertex': branch['labels'][1], 'relation': 'MANY_TO_MANY'}]}
                schema['schema']['edge_types'].append(carrier)
                edges[branch['target']] = carrier
                statistics['edge_type_statistics'].append({'type_id': next_edge,
                    'type_name': branch['target'], 'vertex_type_pair_statistics': [{
                        'source_vertex': branch['labels'][0], 'destination_vertex': branch['labels'][1],
                        'count': partition[index]}]})
                next_edge += 1
                cardinalities[branch['target']] = {'count': partition[index],
                    'evidence': 'estimated', 'candidate': cid,
                    'method': 'source rows partitioned by typed key-domain products; uncalibrated'}
            else:
                carrier = vertices[branch['target']] if kind == 'vertex' else edges[branch['target']]
            for name, column in zip(branch['value_columns'], candidate['columns']):
                add_property(carrier, name, column['type'])
            if branch['presence_column']:
                add_property(carrier, branch['presence_column'], 'BOOL')
            declared.append({'target': branch['target'], 'labels': list(branch['labels']),
                'value_columns': list(branch['value_columns']), 'presence_column': branch['presence_column']})
        declarations[cid] = declared
    statistics['total_edge_count'] = sum(p['count'] for e in statistics['edge_type_statistics']
                                         for p in e['vertex_type_pair_statistics'])
    return {'enumeration': native, 'schema': schema, 'statistics': statistics,
            'accesses': accesses, 'builds': builds, 'failures': failures,
            'evidence': {'physical_access_context': BACKEND, 'executes_queries': False,
                'executes_ddl': False, 'changes_source_database': False,
                'candidate_count': len(native['candidates']), 'access_count': len(accesses),
                'declarations': declarations, 'derived_cardinalities': cardinalities,
                'missing_selectivity_statistics': ['presence predicates', 'materialized scalar property distributions'],
                'time_prediction': False}}
