"""Independent finite COUNT-source validation and exact multigraph comparison.

This module deliberately supports a small complete grammar, not arbitrary Cypher.
Every accepted source consists of mandatory MATCH clauses of fixed one-edge patterns and an
ordered node-key / COUNT(*) projection. No predicate, path, DISTINCT, OPTIONAL,
or unparsed suffix is silently ignored. Graphs describe independent relationship
occurrences (WALK semantics); node and edge identities must never be collapsed.

The resulting COUNT identities are identities over natural-number bags. Machine
integer overflow and runtime maintenance are outside this structural proof.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from pathlib import Path
import re

import yaml


class CountSourceError(ValueError):
    """The proposed carrier lies outside the fully checked finite grammar."""


_TOKEN = re.compile(r"\s+|`(?:[^`]|``)+`|[A-Za-z_][A-Za-z_0-9]*|<-|->|[()\[\]:,.*;\-]|0")


def _tokens(text):
    if not isinstance(text, str):
        raise CountSourceError('Expected query text')
    result, position = [], 0
    while position < len(text):
        match = _TOKEN.match(text, position)
        if match is None:
            raise CountSourceError(f'Unsupported syntax at offset {position}')
        token = match.group()
        position = match.end()
        if token.isspace():
            continue
        if token.startswith('`'):
            result.append(('name', token[1:-1].replace('``', '`')))
        elif token[0].isalpha() or token[0] == '_':
            result.append(('word', token))
        else:
            result.append(('symbol', token))
    return result


class _Parser:
    def __init__(self, text):
        self.tokens = _tokens(text)
        self.position = 0

    def at(self, value):
        if self.position == len(self.tokens):
            return False
        kind, token = self.tokens[self.position]
        return kind != 'name' and token.upper() == value.upper()

    def take(self, value):
        if not self.at(value):
            raise CountSourceError(f'Expected {value!r} at token {self.position}')
        self.position += 1

    def optional(self, value):
        if self.at(value):
            self.position += 1
            return True
        return False

    def name(self):
        if self.position == len(self.tokens):
            raise CountSourceError('Missing identifier')
        kind, value = self.tokens[self.position]
        if kind not in ('name', 'word'):
            raise CountSourceError('Expected identifier')
        self.position += 1
        return value

    def end(self):
        if self.position != len(self.tokens):
            raise CountSourceError(f'Unconsumed syntax at token {self.position}')


def _node(parser, nodes):
    parser.take('(')
    binding = parser.name()
    parser.take(':')
    label = parser.name()
    parser.take(')')
    if binding in nodes and nodes[binding] != (label,):
        raise CountSourceError('Inconsistent label on a repeated node binding')
    nodes[binding] = (label,)
    return binding


def _query(parser):
    nodes, edges, edge_ids = {}, [], set()
    while parser.optional('MATCH'):
        while True:
            left = _node(parser, nodes)
            incoming = parser.optional('<-')
            if not incoming:
                parser.take('-')
            parser.take('[')
            uid = parser.name()
            parser.take(':')
            edge_type = parser.name()
            parser.take(']')
            outgoing = parser.optional('->')
            if not outgoing:
                parser.take('-')
            if incoming and outgoing:
                raise CountSourceError('Two arrowheads are not a fixed directed edge')
            right = _node(parser, nodes)
            if uid in edge_ids or uid in nodes:
                raise CountSourceError('Repeated or node-conflicting relationship binding')
            edge_ids.add(uid)
            edges.append(dict(uid=uid, src=right if incoming else left,
                              dst=left if incoming else right, types=(edge_type,),
                              directed=incoming or outgoing))
            if not parser.optional(','):
                break
    if not edges or edge_ids.intersection(nodes):
        raise CountSourceError('Expected nonempty independent fixed-edge MATCH clauses')
    parser.take('RETURN')
    projections = []
    while True:
        if parser.optional('COUNT'):
            parser.take('(')
            parser.take('*')
            parser.take(')')
            item = dict(kind='count')
        else:
            item = dict(kind='node', binding=parser.name())
            if parser.optional('.'):
                item.update(kind='property', property=parser.name())
        if parser.optional('AS'):
            item['alias'] = parser.name()
        projections.append(item)
        if not parser.optional(','):
            break
    return dict(nodes=nodes, edges=edges), projections


def parse_fixed_count_source(query):
    """Parse the complete finite source grammar, returning graph and projections.

    Unlike the carrier validator this parser does not choose the key layout; the
    returned projections must also be checked by callers before proving a COUNT.
    """
    parser = _Parser(query)
    graph, projections = _query(parser)
    parser.optional(';')
    parser.end()
    return dict(**graph, projections=projections)


def _require(condition, message):
    if not condition:
        raise CountSourceError(message)


def _validate_ddl(text, kind, target, prop, labels):
    parser = _Parser(text)
    if kind == 'vertex':
        for keyword in ('ALTER', 'TABLE'):
            parser.take(keyword)
        _require(parser.name() == target, 'DDL target mismatch')
        for keyword in ('ADD', 'IF', 'NOT', 'EXISTS'):
            parser.take(keyword)
        _require(parser.name() == prop, 'DDL property mismatch')
        for keyword in ('INT64', 'DEFAULT', '0'):
            parser.take(keyword)
    else:
        for keyword in ('CREATE', 'REL', 'TABLE', 'IF', 'NOT', 'EXISTS'):
            parser.take(keyword)
        _require(parser.name() == target, 'DDL target mismatch')
        parser.take('(')
        parser.take('FROM')
        _require(parser.name() == labels[0], 'DDL source key label mismatch')
        parser.take('TO')
        _require(parser.name() == labels[1], 'DDL destination key label mismatch')
        parser.take(',')
        _require(parser.name() == prop, 'DDL value property mismatch')
        parser.take('INT64')
        parser.take(')')
    parser.optional(';')
    parser.end()


def validate_count_candidate(candidate, build, *, primary_keys):
    """Return a checked carrier definition or raise CountSourceError.

    ``primary_keys`` is a schema-derived label -> tuple(primary-key columns) map.
    Candidate declarations alone do not establish identity-key correctness.
    """
    try:
        cid = candidate['id']
        columns, storage = candidate['columns'], candidate['storage']
        _require(candidate['kind'] == 1 and candidate['predicates'] == [],
                 'Expected predicate-free aggregate candidate')
        _require(len(columns) == 1 and columns[0]['kind'] == 1
                 and columns[0]['distinct'] is False and columns[0]['type'] == 'INT64',
                 'Expected a public non-DISTINCT INT64 COUNT column')
        validation = candidate['validation']
        _require(validation['source_binding'] == 'passed'
                 and validation['semantic_proof'] == 'rule_checked_under_declared_contracts',
                 'Candidate source validation was not successful')
        for field in ('unique_key', 'covers_all_keys', 'preserves_group_presence', 'preserves_null'):
            _require(storage[field] is True, 'Missing storage contract: ' + field)
        _require(isinstance(storage['scalar_types'], list) and 'INT64' in storage['scalar_types']
                 and all(isinstance(value, str) for value in storage['scalar_types']),
                 'Storage capabilities do not include the INT64 COUNT payload')
        kind, keys = storage['kind'], candidate['keys']
        _require(kind in ('vertex', 'derived_edge'), 'Unsupported carrier storage kind')
        _require(len(keys) == (1 if kind == 'vertex' else 2) and len(set(keys)) == len(keys),
                 'Wrong key cardinality or repeated carrier key')
        source = parse_fixed_count_source(candidate['source_query'])
        declared_nodes = {node['binding']: tuple(node['labels']) for node in candidate['nodes']}
        _require(len(declared_nodes) == len(candidate['nodes']) and declared_nodes == source['nodes'],
                 'Declared source nodes do not match the complete parsed source')
        _require(all(key in source['nodes'] for key in keys), 'Unbound carrier key')
        for labels in source['nodes'].values():
            identity = primary_keys.get(labels[0], ())
            _require(len(labels) == 1 and len(identity) == 1 and isinstance(identity[0], str)
                     and bool(identity[0]), 'Source label does not have a verified single primary key')
        expected_source = [dict(kind='node', binding=key, alias=f'key_{i}')
                           for i, key in enumerate(keys)] + [dict(kind='count', alias='value_0')]
        _require(source['projections'] == expected_source,
                 'Source RETURN is not the declared ordered node keys and COUNT(*)')
        _require(len(build['branches']) == 1, 'Expected exactly one storage branch')
        branch = build['branches'][0]
        _require(branch['endpoint_encoding'] == 'primary_keys', 'Unsupported endpoint encoding')
        _require(len(branch['value_columns']) == 1, 'Expected exactly one value property')
        target, prop = branch['target'], branch['value_columns'][0]
        labels = [source['nodes'][key][0] for key in keys]
        _require(isinstance(branch['labels'], (list, tuple)) and tuple(branch['labels']) == tuple(labels),
                 'Branch labels do not follow the declared key order')
        _require(branch.get('presence_column') is None, 'Unexpected extra presence column')
        if kind == 'vertex':
            _require(target == labels[0], 'Node carrier target is not its key label')
            _require(branch.get('presence_count_column') == prop,
                     'Node carrier does not expose COUNT group presence')
        else:
            _require(branch.get('presence_count_column') is None,
                     'Unexpected relationship presence property')
        parser = _Parser(branch['fill'])
        parser.take('FILL')
        _require(parser.name() == target, 'FILL target mismatch')
        parser.take('(')
        if kind == 'vertex':
            _require(parser.name() == prop, 'FILL target property mismatch')
        parser.take(')')
        parser.take('FROM')
        parser.take('(')
        fill_graph, fill_projections = _query(parser)
        parser.take(')')
        parser.optional(';')
        parser.end()
        _require(fill_graph['nodes'] == source['nodes'] and fill_graph['edges'] == source['edges'],
                 'Actual FILL body differs from candidate source body')
        key_properties = {key: primary_keys[source['nodes'][key][0]][0] for key in keys}
        expected_fill = [dict(kind='property', binding=key, property=key_properties[key]) for key in keys]
        expected_fill.append(dict(kind='count'))
        _require(fill_projections == expected_fill,
                 'FILL RETURN is not ordered primary-key identities followed by COUNT(*)')
        _require(len(branch['ddl']) == 1, 'Expected exactly one complete carrier DDL')
        _validate_ddl(branch['ddl'][0], kind, target, prop, labels)
        _require(build['commands'] == branch['ddl'] + [branch['fill']],
                 'Actual command list differs from the validated DDL and FILL')
        return dict(id=cid, candidate_id=cid, table=target, property=prop, storage_kind=kind,
                    keys=list(keys), nodes=source['nodes'], edges=source['edges'],
                    source_query=candidate['source_query'], fill=branch['fill'],
                    default_zero=kind == 'vertex', unique_key=True, complete_source=True,
                    key_properties=key_properties, source_contract='complete_fixed_MATCH_keyed_COUNT_star',
                    arithmetic_domain='natural_number_bags_without_INT64_overflow')
    except (KeyError, TypeError, IndexError) as error:
        raise CountSourceError('Missing or malformed carrier metadata: ' + str(error)) from error


def _schema_primary_keys(enumeration):
    schema = enumeration['input']['schema']
    if isinstance(schema, (str, Path)):
        schema = yaml.safe_load(Path(schema).read_text())
    schema = schema.get('schema', schema)
    result = {}
    for vertex in schema['vertex_types']:
        name = vertex['type_name']
        _require(name not in result, 'Duplicate source label in schema')
        result[name] = tuple(vertex['primary_keys'])
    return result


def build_count_catalog(enumeration, builds):
    """Return only fully validated carriers; unsupported candidates are excluded.

    Use ``validate_count_candidate`` to obtain a particular exclusion's reason.
    Missing schema or ambiguous duplicate candidate IDs invalidate the catalog.
    """
    primary_keys = _schema_primary_keys(enumeration)
    result, seen = {}, set()
    for candidate in enumeration['candidates']:
        cid = candidate['id']
        _require(cid not in seen, 'Duplicate candidate identifier')
        seen.add(cid)
        try:
            result[cid] = validate_count_candidate(candidate, builds.get(cid, {}), primary_keys=primary_keys)
        except CountSourceError:
            continue
    return result


def _normalized_graph(graph):
    nodes = graph['nodes']
    if not isinstance(nodes, Mapping):
        raise ValueError('Nodes must be a mapping of occurrence IDs to labels')
    normalized_nodes = {}
    for uid, labels in nodes.items():
        if isinstance(labels, str) or not isinstance(labels, (list, tuple)):
            raise ValueError('Node labels must be a tuple/list')
        if not all(isinstance(label, str) for label in labels):
            raise ValueError('Invalid node label')
        normalized_nodes[uid] = tuple(sorted(labels))
    edges, seen = [], set()
    for edge in graph['edges']:
        uid, src, dst = edge['uid'], edge['src'], edge['dst']
        if uid in seen or src not in nodes or dst not in nodes:
            raise ValueError('Invalid relationship occurrence identity or endpoint')
        if not isinstance(edge['directed'], bool):
            raise ValueError('Relationship direction must be explicit')
        types = edge['types']
        if isinstance(types, str) or not isinstance(types, (list, tuple)):
            raise ValueError('Relationship types must be a tuple/list')
        if not all(isinstance(label, str) for label in types):
            raise ValueError('Invalid relationship type')
        seen.add(uid)
        edges.append((src, dst, tuple(sorted(types)), edge['directed']))
    return normalized_nodes, edges


def exact_graph_isomorphism(left, right, fixed_mapping=None):
    """Return a complete node bijection preserving labels, directions and edges.

    Edge IDs identify separate occurrences; they need not spell the same across
    graphs. A Counter preserves parallel occurrences, including self-loops. All
    nodes (also isolated ones) must participate in the bijection. ``fixed_mapping``
    constrains any already identified interface bindings.
    """
    try:
        left_nodes, left_edges = _normalized_graph(left)
        right_nodes, right_edges = _normalized_graph(right)
        if len(left_nodes) != len(right_nodes) or len(left_edges) != len(right_edges):
            return None
        mapping = dict(fixed_mapping or {})
        if len(set(mapping.values())) != len(mapping):
            return None
        if any(a not in left_nodes or b not in right_nodes or left_nodes[a] != right_nodes[b]
               for a, b in mapping.items()):
            return None
        # Assign an ordinal rather than sorting arbitrary user-supplied node IDs.
        right_order = {uid: i for i, uid in enumerate(right_nodes)}

        def edge_key(edge, relabel):
            src, dst, types, directed = edge
            a, b = right_order[relabel[src]], right_order[relabel[dst]]
            if not directed and a > b:
                a, b = b, a
            return a, b, types, directed

        identity = {uid: uid for uid in right_nodes}
        target = Counter(edge_key(edge, identity) for edge in right_edges)
        pending = sorted((uid for uid in left_nodes if uid not in mapping),
                         key=lambda uid: sum(label == left_nodes[uid] for label in right_nodes.values()))
        used = set(mapping.values())

        def search(position):
            # Check all edges whose endpoints have already been assigned. This
            # rejects wrong direction/multiplicity before exploring descendants.
            partial = Counter(edge_key(edge, mapping) for edge in left_edges
                              if edge[0] in mapping and edge[1] in mapping)
            if any(count > target[key] for key, count in partial.items()):
                return None
            if position == len(pending):
                return dict(mapping) if partial == target else None
            src = pending[position]
            for dst in right_nodes:
                if dst in used or left_nodes[src] != right_nodes[dst]:
                    continue
                mapping[src] = dst
                used.add(dst)
                found = search(position + 1)
                if found is not None:
                    return found
                used.remove(dst)
                del mapping[src]
            return None

        return search(0)
    except (KeyError, TypeError, ValueError):
        return None
