#!/usr/bin/env python3
"""Conservative, reproducible coverage checks against original manual FILLs.

This is a test oracle, never candidate-generation input. It compares parsed
graphs, typed key domains, scalar expressions and physical carriers. Unproved
defaults, recursive bounds and dependency substitutions remain conditions.
Definition correspondence, proposed reads and observed execution are separate.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import copy
import hashlib
from datetime import datetime
from itertools import permutations, product
import json
from math import factorial, isfinite
import operator
from pathlib import Path
import re

import yaml

if __package__:
    from .manual_index_catalog import make_catalog, runtime_markers
    from .rewrite_index_query import Unsupported, decode, query_stages, tokens, top_keyword
else:
    from manual_index_catalog import make_catalog, runtime_markers
    from rewrite_index_query import Unsupported, decode, query_stages, tokens, top_keyword


AGGREGATES = {'COUNT', 'SUM', 'MIN', 'MAX', 'AVG', 'COLLECT'}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def text_digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def write_atomic(path, text):
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(text)
    temporary.replace(path)


def sequence(items):
    return items[0] if len(items) == 1 else ('sequence', tuple(items))


def expression(text, environment):
    """Restricted expression tree: preserve operators, grouping, literals/CASE.

    Only projection aliases are substituted. No commutative, arithmetic or
    floating-point reassociation is performed.
    """
    ts = tokens(text)

    def parse(begin, end):
        result, i = [], begin
        while i < end:
            t = ts[i]
            value = decode(t['text'])
            if t['kind'] == 'parameter':
                raise Unsupported('Runtime parameters cannot appear in a reusable definition')
            if t['text'] == '(':
                stop, level = i + 1, 1
                while stop < end and level:
                    level += (ts[stop]['text'] == '(') - (ts[stop]['text'] == ')')
                    stop += 1
                if level:
                    raise Unsupported('Unbalanced expression')
                result.append(parse(i + 1, stop - 1))
                i = stop
                continue
            name_like = t['kind'] == 'word' or t['text'].startswith('`')
            if name_like and value.upper() != 'CASE' and i + 1 < end and ts[i + 1]['text'] == '(':
                stop, level, start, args = i + 2, 1, i + 2, []
                while stop < end:
                    token = ts[stop]['text']
                    level += (token == '(') - (token == ')')
                    if level == 0 or token == ',' and level == 1:
                        args.append(parse(start, stop))
                        start = stop + 1
                    if level == 0:
                        break
                    stop += 1
                if level:
                    raise Unsupported('Unbalanced function call')
                result.append(('call', value.upper(), tuple(args)))
                i = stop + 1
                continue
            if t['kind'] == 'quoted' and not t['text'].startswith('`'):
                try:
                    result.append(('literal', ast.literal_eval(t['text'])))
                except (SyntaxError, ValueError):
                    result.append(('literal_token', t['text']))
            elif name_like:
                # The name after '.' is a property, never a projection alias.
                if i > begin and ts[i - 1]['text'] == '.':
                    result.append(('property', value))
                elif value in environment:
                    result.append(environment[value])
                elif value.upper() in {'CASE', 'WHEN', 'THEN', 'ELSE', 'END', 'IS', 'NOT', 'NULL', 'TRUE', 'FALSE', 'AND', 'OR', 'DISTINCT', 'IN'}:
                    result.append(('keyword', value.upper()))
                else:
                    raise Unsupported('Unbound expression name: ' + value)
            else:
                result.append(('token', t['text']))
            i += 1
        return normalize_case(sequence(result))
    return parse(0, len(ts))


def normalize_case(tree):
    """CASE predicate WHEN TRUE -> CASE WHEN predicate, preserving branches."""
    if tree[0] != 'sequence':
        return tree
    items = list(tree[1])
    if not items or items[0] != ('keyword', 'CASE') or items[-1] != ('keyword', 'END'):
        return tree
    level, markers = 0, []
    for i, item in enumerate(items[1:-1], 1):
        if item == ('keyword', 'CASE'):
            level += 1
        elif item == ('keyword', 'END'):
            level -= 1
        elif level == 0 and item in [('keyword', word) for word in ('WHEN', 'THEN', 'ELSE')]:
            markers.append((i, item[1]))
    if [name for _, name in markers] != ['WHEN', 'THEN', 'ELSE']:
        return tree
    when, then, otherwise = [i for i, _ in markers]
    test, condition = sequence(items[1:when]), sequence(items[when + 1:then])
    then_value = normalize_case(sequence(items[then + 1:otherwise]))
    else_value = normalize_case(sequence(items[otherwise + 1:-1]))
    if test == ('sequence', ()):
        return ('case', condition, then_value, else_value)
    if condition == ('keyword', 'TRUE'):
        return ('case', test, then_value, else_value)
    return ('case', ('sequence', (test, ('token', '='), condition)), then_value, else_value)


class Schema:
    def __init__(self, schema, constraints=None):
        raw = schema.get('schema', schema)
        self.labels = {v['type_name']: v for v in raw['vertex_types']}
        self.primary = {name: row.get('primary_keys', []) for name, row in self.labels.items()}
        self.relations, self.aliases = {}, {}
        for row in raw['edge_types']:
            name = row['type_name']
            pairs = [(name, p['source_vertex'], p['destination_vertex']) for p in row['vertex_type_pair_relations']]
            self.relations[name] = tuple(sorted(pairs))
            self.aliases[name] = self.relations[name]
            if len(pairs) > 1:
                for triple in pairs:
                    self.aliases['_'.join(triple)] = (triple,)
        self.constraints = constraints or {}

    def label(self, name):
        matches = [label for label in self.labels if label.casefold() == name.casefold()]
        return matches[0] if len(matches) == 1 else name

    def relation(self, name):
        matches = [label for label in self.aliases if label.casefold() == name.casefold()]
        return matches[0] if len(matches) == 1 else name

    def types(self, names, source_labels=(), destination_labels=(), recursive=False):
        triples = set()
        for name in names:
            if name not in self.aliases:
                triples.add((name, '?', '?'))
            else:
                triples.update(self.aliases[name])
        if not recursive:
            triples = {t for t in triples if t[1] == '?' or
                       (not source_labels or t[1] in source_labels) and
                       (not destination_labels or t[2] in destination_labels)}
        return tuple(sorted(triples))


def graph_name(name, environment):
    node = environment.get(name, ('name', name))
    if node[0] != 'name':
        raise Unsupported('A scalar projection is used as a graph binding')
    return node[1]


def parse_pattern(text, model, environment, optional):
    ts = tokens(text)
    if not ts or ts[0]['text'] != '(' or ts[-1]['text'] != ')':
        raise Unsupported('Unsupported tokens outside graph patterns')
    nodes = []
    for i, t in enumerate(ts):
        if t['text'] != '(' or t['depth'] != 0:
            continue
        j = i + 1
        while j < len(ts) and not (ts[j]['text'] == ')' and ts[j]['depth'] == 0):
            j += 1
        if j == len(ts):
            raise Unsupported('Unbalanced node pattern')
        body = ts[i + 1:j]
        if body and body[0]['text'] != ':':
            raw_name = decode(body.pop(0)['text'])
            if raw_name not in environment:
                name = raw_name if raw_name not in model['nodes'] else '__scope_' + str(len(model['nodes'])) + '_' + raw_name
                environment[raw_name] = ('name', name)
            name = graph_name(raw_name, environment)
        else:
            name = '__anonymous_' + str(len(model['nodes']))
        labels = []
        while body:
            if len(body) < 2 or body.pop(0)['text'] not in (':', '|'):
                raise Unsupported('Node maps and pattern predicates need an explicit normalization rule')
            labels.append(decode(body.pop(0)['text']))
        previous = model['nodes'].get(name, [])
        domain = sorted(set(previous) & set(labels) if previous and labels else set(previous) | set(labels))
        if previous and labels and not domain:
            raise Unsupported('Contradictory repeated node domains')
        if (optional and name in model['nodes'] and labels and domain != previous and
                model['node_optional'].get(name) != optional):
            raise Unsupported('OPTIONAL outer label predicate needs a separate domain proof')
        model['nodes'][name] = domain
        model['node_optional'].setdefault(name, optional)
        if not optional:
            model['nonnull'].add(name)
        nodes.append((i, j, name))
    if not nodes:
        raise Unsupported('MATCH without a supported node pattern')
    for left, right in zip(nodes, nodes[1:]):
        between = ts[left[1] + 1:right[0]]
        if between and between[0]['text'] == ',':
            if len(between) != 1:
                raise Unsupported('Unsupported pattern separator')
            continue
        if not between:
            raise Unsupported('Adjacent node patterns without an edge')
        opening = next((i for i, t in enumerate(between) if t['text'] == '['), None)
        closing = next((i for i, t in enumerate(between) if t['text'] == ']'), None)
        if opening is None or closing is None:
            raise Unsupported('Explicit relationship brackets required')
        body = list(between[opening + 1:closing])
        if body and body[0]['text'] not in (':', '*'):
            raw_name = decode(body.pop(0)['text'])
            if raw_name not in environment:
                previous_names = {e['name'] for e in model['edges']}
                rel_name = raw_name if raw_name not in previous_names else '__scope_rel_' + str(len(model['edges'])) + '_' + raw_name
                environment[raw_name] = ('name', rel_name)
            rel_name = graph_name(raw_name, environment)
        else:
            rel_name = '__rel_' + str(len(model['edges']))
        names = []
        while body and body[0]['text'] in (':', '|'):
            body.pop(0)
            if not body:
                raise Unsupported('Missing relationship label')
            names.append(decode(body.pop(0)['text']))
        if not names:
            raise Unsupported('Untyped relationship pattern')
        bounds = (1, 1)
        if body:
            if body.pop(0)['text'] != '*':
                raise Unsupported('Unsupported relationship modifier')
            raw = ''.join(t['text'] for t in body)
            if '..' in raw:
                lo, hi = raw.split('..')
                bounds = (int(lo or 1), int(hi) if hi else None)
            elif not raw or raw.isdigit():
                bounds = (1, None) if not raw else (int(raw), int(raw))
            else:
                raise Unsupported('Unsupported path bounds')
        prefix = ''.join(t['text'] for t in between[:opening])
        suffix = ''.join(t['text'] for t in between[closing + 1:])
        if (prefix, suffix) == ('<-', '-'):
            source, target, directed = right[2], left[2], True
        elif (prefix, suffix) == ('-', '->'):
            source, target, directed = left[2], right[2], True
        elif (prefix, suffix) == ('-', '-'):
            source, target, directed = left[2], right[2], False
        else:
            raise Unsupported('Unsupported relationship orientation')
        model['edges'].append({'name': rel_name, 'source': source, 'target': target,
                              'types': names, 'bounds': bounds, 'directed': directed, 'optional': optional})
        if not optional:
            model['nonnull'].add(rel_name)


def parse_source(source, key_count, schema):
    if runtime_markers(source):
        raise Unsupported('Runtime-dependent definition')
    source_tokens = tokens(source)
    if any(top_keyword(source_tokens, i, {'CREATE', 'MERGE', 'SET', 'DELETE', 'DETACH', 'FILL', 'ALTER', 'DROP', 'REMOVE', 'COPY', 'LOAD', 'FOREACH'})
           for i in range(len(source_tokens))):
        raise Unsupported('Materialized source must be read-only')
    if any(t['text'].upper() in {'RAND', 'RANDOM', 'NOW'} and i + 1 < len(source_tokens) and source_tokens[i + 1]['text'] == '('
           for i, t in enumerate(source_tokens)):
        raise Unsupported('Volatile functions cannot establish stored-definition equivalence')
    stages = query_stages(source)
    if not stages or stages[-1]['keyword'] != 'RETURN':
        raise Unsupported('Final RETURN required')
    model = {'nodes': {}, 'node_optional': {}, 'edges': [], 'nonnull': set(), 'filters': [], 'groups': [],
             'conditions': [], 'keys': [], 'values': [], 'distinct': stages[-1]['distinct']}
    environment, last, optional_number = {}, 0, 0
    for stage in stages:
        prefix = source[last:stage['projection']]
        ts, clauses, i = tokens(prefix), [], 0
        while i < len(ts):
            if top_keyword(ts, i, {'OPTIONAL'}):
                if i + 1 >= len(ts) or ts[i + 1]['text'].upper() != 'MATCH':
                    raise Unsupported('Malformed OPTIONAL MATCH')
                clauses.append((ts[i]['begin'], ts[i + 1]['end'], 'OPTIONAL'))
                i += 2
                continue
            if top_keyword(ts, i, {'MATCH', 'WHERE'}):
                clauses.append((ts[i]['begin'], ts[i]['end'], ts[i]['text'].upper()))
            elif top_keyword(ts, i, {'UNWIND', 'ORDER', 'LIMIT', 'SKIP', 'CALL', 'UNION'}):
                raise Unsupported('Unsupported query operator in definition')
            i += 1
        if ts and not clauses:
            raise Unsupported('Unrecognized query prefix')
        optional = 0
        for n, (begin, end, kind) in enumerate(clauses):
            finish = clauses[n + 1][0] if n + 1 < len(clauses) else len(prefix)
            body = prefix[end:finish]
            if kind == 'WHERE':
                model['filters'].append((len(model['groups']), optional, expression(body, environment)))
            else:
                if kind == 'OPTIONAL':
                    optional_number += 1
                    optional = optional_number
                else:
                    optional = 0
                parse_pattern(body, model, environment, optional)
        # The real binder obtains omitted node labels from typed relationship
        # endpoints. Reproduce only that schema consequence for the independent
        # audit; no workload or manual-index identity is used to guess a type.
        for name in model['nodes']:
            model['nodes'][name] = sorted({schema.label(label) for label in model['nodes'][name]})
        for edge in model['edges']:
            edge['types'] = [schema.relation(label) for label in edge['types']]
        changed = True
        while changed:
            changed = False
            for edge in model['edges']:
                if not edge['directed'] or edge['bounds'] != (1, 1):
                    continue
                source_labels, target_labels = model['nodes'][edge['source']], model['nodes'][edge['target']]
                triples = schema.types(edge['types'], source_labels, target_labels)
                if not triples or any(t[1] == '?' for t in triples):
                    continue
                for position, binding in ((1, edge['source']), (2, edge['target'])):
                    # An OPTIONAL relation restricts its actual witnesses,
                    # not the previously bound key domain. Retain that domain
                    # even when the outer binding came from an earlier
                    # OPTIONAL and is therefore nullable.
                    if edge['optional'] and model['node_optional'].get(binding) != edge['optional']:
                        continue
                    previous = model['nodes'][binding]
                    inferred = sorted({t[position] for t in triples})
                    if previous != inferred:
                        model['nodes'][binding] = inferred
                        changed = True
        values = [expression(item['expression'], environment) for item in stage['items']]
        raw_aggregates = [any(t['text'].upper() in AGGREGATES and i + 1 < len(tokens(item['expression']))
                              and tokens(item['expression'])[i + 1]['text'] == '('
                              for i, t in enumerate(tokens(item['expression']))) for item in stage['items']]
        if any(raw_aggregates):
            model['groups'].append([v for v, aggregate in zip(values, raw_aggregates) if not aggregate])
        if stage['keyword'] == 'WITH':
            if stage['distinct']:
                # A DISTINCT endpoint seed is required for safe per-edge SET
                # sources on parallel carriers. It equals a manual source
                # without that seed only under an independently declared
                # uniqueness premise; otherwise preserve the coverage gap.
                edge = model['edges'][0] if len(model['edges']) == 1 else None
                safe = (last == 0 and not any(raw_aggregates) and not model['filters'] and
                        not model['groups'] and len(model['nodes']) == 2 and edge is not None and
                        not edge['optional'] and edge['directed'] and edge['bounds'] == (1, 1) and
                        len(values) == 2 and set(values) == {('name', edge['source']), ('name', edge['target'])})
                actual = set(schema.types(edge['types'], model['nodes'][edge['source']],
                                          model['nodes'][edge['target']])) if safe else set()
                proof = next((rule for rule in schema.constraints.get('relationships', [])
                              if rule.get('unique_endpoints') and actual and
                              actual <= set(schema.types(rule.get('types', [])))), None)
                if not safe or proof is None:
                    raise Unsupported('Intermediate DISTINCT requires a multiplicity proof')
                model['conditions'].append('initial_endpoint_distinct_is_redundant_under_unique_relationship_endpoints:' +
                                           ','.join(sorted(edge['types'])))
            following = {}
            for item, value in zip(stage['items'], values):
                name = item['alias']
                if name is None:
                    ts_item = tokens(item['expression'])
                    if len(ts_item) != 1:
                        raise Unsupported('Nonvariable WITH projection requires an alias')
                    name = decode(ts_item[0]['text'])
                if name in following:
                    raise Unsupported('Duplicate projection name')
                following[name] = value
            environment = following
        else:
            if len(values) < key_count:
                raise Unsupported('Insufficient key projections')
            for value in values[:key_count]:
                node = key_origin(value, model, schema)
                if node not in model['nodes']:
                    raise Unsupported('Output key is not a graph node')
                model['keys'].append(node)
                if len(model['nodes'][node]) > 1 and value[0] != 'name':
                    model['conditions'].append('manual_numeric_keys_preserve_typed_identity:' + ','.join(model['nodes'][node]))
            model['values'] = values[key_count:]
            if any(t['text'] != ';' for t in tokens(source[stage['tail']:])):
                raise Unsupported('Final ORDER/LIMIT is not a full-domain definition')
        last = stage['tail']
    if len(set(model['keys'])) != len(model['keys']):
        raise Unsupported('Repeated output graph key')
    return model


def key_origin(value, model, schema):
    if value[0] == 'name':
        return value[1]
    if value[0] == 'sequence' and len(value[1]) == 3:
        node, dot, prop = value[1]
        if node[0] == 'name' and dot == ('token', '.') and prop[0] == 'property':
            domains = model['nodes'].get(node[1], [])
            if domains and all(schema.primary.get(label) == [prop[1]] for label in domains):
                return node[1]
    raise Unsupported('Key must be a graph variable or its declared single primary key')


def unwrap_fill(unit):
    ts = tokens(unit['build_statement'])
    if not ts or ts[0]['text'].upper() != 'FILL':
        raise Unsupported('Only explicit manual FILL definitions are supported')
    at = next((i for i, t in enumerate(ts) if t['depth'] == 0 and t['text'].upper() == 'FROM'), None)
    if at is None or ts[at + 1]['text'] != '(' or ts[-1]['text'] != ')':
        raise Unsupported('Malformed FILL body')
    return unit['build_statement'][ts[at + 1]['end']:ts[-1]['begin']]


def manual_contract(unit, schema):
    from myscripts.manual_index_catalog import validated_presence_property
    presence = validated_presence_property(unit)
    table = unit['table']
    kind = 'vertex' if table in schema.labels else 'edge' if table in schema.relations else 'derived_edge'
    columns, defaults, default_cypher, default_values = [], {}, {}, {}
    for statement in unit['schema_statements']:
        ts = tokens(statement)
        if kind != 'derived_edge':
            name = unit['properties'][len(columns)]
            pos = next(i for i, t in enumerate(ts) if decode(t['text']) == name)
            typ = ts[pos + 1]['text'].upper()
            default = next((i for i in range(pos + 2, len(ts)) if ts[i]['text'].upper() == 'DEFAULT'), None)
            columns.append({'name': name, 'type': typ})
            literal = statement[ts[default]['end']:].rstrip(';').strip() if default is not None else 'NULL'
            defaults[name] = expression(literal, {})
            default_cypher[name] = literal
            try:
                default_values[name] = None if literal.upper() == 'NULL' else ast.literal_eval(literal)
            except (ValueError, SyntaxError):
                default_values[name] = {'unevaluated_cypher': literal}
        else:
            for i, t in enumerate(ts[:-1]):
                if t['depth'] == 1 and ts[i + 1]['text'].upper() in ('INT64', 'DOUBLE', 'STRING', 'BOOL'):
                    columns.append({'name': decode(t['text']), 'type': ts[i + 1]['text'].upper()})
    if presence:
        # A validated existence bit is physical group-presence state. It is
        # compared to native presence handling, not an independent business
        # scalar that would require an extra computation column.
        columns = [column for column in columns if column['name'] != presence]
        for mapping in (defaults, default_cypher, default_values): mapping.pop(presence, None)
    return {'kind': kind, 'relationship_type': table if kind == 'edge' else None,
            'key_count': 1 if kind == 'vertex' else 2, 'columns': columns, 'defaults': defaults,
            'default_cypher': default_cypher, 'default_values': default_values,
            **({'presence_protocol': {'property': presence, 'validated': True,
                                     'matched_value': True, 'default': False}} if presence else {}),
            'dependencies': list(unit.get('build_dependencies', []))}


def inline_dependencies(model, unit, units, schema):
    result, inlined = copy.deepcopy(model), []
    for dependency in unit.get('build_dependencies', []):
        other = units[dependency]
        contract = manual_contract(other, schema)
        if contract['kind'] != 'derived_edge' or contract['columns']:
            continue
        body = parse_source(unwrap_fill(other), 2, schema)
        unique_paths = recursive_key_uniqueness(body, schema)
        if body['values'] or body['filters'] or body['groups'] or not (body['distinct'] or unique_paths):
            continue
        replacement = []
        for index, edge in enumerate(result['edges']):
            if edge['types'] != [other['table']] or edge['bounds'] != (1, 1) or not edge['directed']:
                replacement.append(edge)
                continue
            mapping = {body['keys'][0]: edge['source'], body['keys'][1]: edge['target']}
            mapping.update({name: '__dependency_' + str(index) + '_' + name for name in body['nodes'] if name not in mapping})
            for name, labels in body['nodes'].items():
                target = mapping[name]
                previous = result['nodes'].get(target, [])
                if previous and labels and not set(previous) <= set(labels):
                    raise Unsupported('Dependency endpoint domain differs from the consuming pattern')
                result['nodes'].setdefault(target, labels)
            for source in body['edges']:
                new = {**source, 'source': mapping[source['source']], 'target': mapping[source['target']],
                       'name': '__dependency_edge_' + str(index) + '_' + source['name'], 'optional': edge['optional']}
                replacement.append(new)
            inlined.append(dependency)
            if unique_paths:
                result['conditions'].extend(unique_paths)
            else:
                result['conditions'].append('dependency_set_edges_equal_inlined_path_bags:' + dependency)
        result['edges'] = replacement
    return result, sorted(set(inlined))


def distinct_edge_condition(model, counted, schema):
    """Sufficient proof premise: the counted edge determines the entire row."""
    selected = next((e for e in model['edges'] if e['name'] == counted), None)
    if selected is None or selected['optional'] or selected['bounds'] != (1, 1):
        return None
    determined = {selected['source'], selected['target']}
    # NeuG's DISTINCT relationship value can collapse parallel edges sharing
    # typed endpoints. Creator functionality alone does not prove COUNT(edge)
    # equals COUNT(DISTINCT edge); require this additional explicit premise.
    remaining = [e for e in model['edges'] if e is not selected]
    premises = ['counted_relationship_identity_has_unique_endpoints:' + ','.join(sorted(selected['types']))]
    while remaining:
        progress = False
        for edge in list(remaining):
            if edge['optional'] or not edge['directed'] or edge['bounds'] != (1, 1):
                continue
            actual = set(schema.types(edge['types']))
            for rule in schema.constraints.get('relationships', []):
                declared = set(schema.types(rule.get('types', [])))
                if not actual or not actual <= declared:
                    continue
                source, target = edge['source'], edge['target']
                direction = ('outgoing' if source in determined and rule.get('at_most_one_outgoing')
                             else 'incoming' if target in determined and rule.get('at_most_one_incoming') else None)
                if direction is None:
                    continue
                determined.update((source, target))
                remaining.remove(edge)
                premises.append('at_most_one_' + direction + ':' + ','.join(sorted(rule['types'])))
                progress = True
                break
        if not progress:
            return None
    if set(model['nodes']) - determined:
        return None
    return premises


def recursive_key_uniqueness(model, schema):
    """Prove bag/set equality only for a complete typed recursive endpoint key.

    A functional destination does not rule out two paths to that destination.
    The explicit finite/unique-path declaration is therefore required, and no
    extra joins, filters, aggregates or dropped endpoint may hide multiplicity.
    """
    if (len(model['edges']) != 1 or model['values'] or model['groups'] or
            model['filters'] or len(model['keys']) != 2):
        return None
    edge = model['edges'][0]
    if (not edge['directed'] or edge['optional'] or edge['bounds'] == (1, 1) or
            set(model['keys']) != {edge['source'], edge['target']} or
            set(model['nodes']) != set(model['keys'])):
        return None
    source = set(model['nodes'][edge['source']])
    target = set(model['nodes'][edge['target']])
    types = set(schema.types(edge['types'], recursive=True))
    lower, upper = edge['bounds']
    upper = 18446744073709551615 if upper is None else upper
    for proof in schema.constraints.get('recursive_paths', []):
        if (proof.get('finite_matches') and proof.get('unique_path') and
                proof.get('path_semantics', 'WALK') == 'WALK' and
                proof.get('lower_bound') == lower and
                proof.get('upper_bound', 0) >= upper and
                source and source <= set(proof.get('source_labels', [])) and
                target and target <= set(proof.get('destination_labels', [])) and
                types == set(schema.types(proof.get('relationship_types', []), recursive=True))):
            return ['finite_recursive_matches:' + digest(proof),
                    'unique_recursive_path_per_typed_endpoint_pair:' + digest(proof)]
    return None


_UNKNOWN = object()


def _constant_expression(tree):
    """Evaluate only closed scalar arithmetic used in explicit defaults."""
    if tree[0] == 'literal':
        return tree[1]
    if tree[0] == 'keyword' and tree[1] in {'NULL', 'TRUE', 'FALSE'}:
        return {'NULL': None, 'TRUE': True, 'FALSE': False}[tree[1]]
    if tree[0] == 'case':
        condition = _constant_expression(tree[1])
        if condition is _UNKNOWN:
            return _UNKNOWN
        return _constant_expression(tree[2] if condition is True else tree[3])
    if tree[0] not in {'token', 'sequence'}:
        return _UNKNOWN
    pieces = []
    for child in tree[1] if tree[0] == 'sequence' else [tree]:
        if child[0] == 'token':
            pieces.append(child[1])
        else:
            value = _constant_expression(child)
            if value is _UNKNOWN or isinstance(value, (str, bool)):
                return _UNKNOWN
            pieces.append('(' + repr(value) + ')')
    source = ''.join(pieces).replace('<>', '!=')
    binary = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
    comparisons = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
                   ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}

    def evaluate(node):
        if isinstance(node, ast.Constant) and (type(node.value) in (int, float) or node.value is None):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = evaluate(node.operand)
            return None if value is None else (1 if isinstance(node.op, ast.UAdd) else -1) * value
        if isinstance(node, ast.BinOp) and type(node.op) in binary:
            left, right = evaluate(node.left), evaluate(node.right)
            return None if left is None or right is None else binary[type(node.op)](left, right)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in comparisons:
            left, right = evaluate(node.left), evaluate(node.comparators[0])
            return None if left is None or right is None else comparisons[type(node.ops[0])](left, right)
        raise ValueError('Unsupported constant expression')

    try:
        result = evaluate(ast.parse(source.replace('=', '==') if source.count('=') == 1 and
                                    not any(op in source for op in ('>=', '<=', '!=')) else source, mode='eval').body)
        return result if result is None or isinstance(result, bool) or isfinite(result) else _UNKNOWN
    except (ValueError, SyntaxError, TypeError, OverflowError, ZeroDivisionError):
        return _UNKNOWN


def _property_atoms(items):
    result, i = [], 0
    while i < len(items):
        if (i + 2 < len(items) and items[i][0] == 'name' and
                items[i + 1] == ('token', '.') and items[i + 2][0] == 'property'):
            result.append(('sequence', items[i:i + 3]))
            i += 3
        else:
            result.append(items[i])
            i += 1
    return tuple(result)


def _nonnull_expression(tree, model, schema):
    if tree[0] == 'name':
        return tree[1] in model['nonnull']
    if tree[0] in {'literal', 'token'}:
        value = _constant_expression(tree)
        return value is not _UNKNOWN and value is not None
    if tree[0] == 'call':
        function, args = tree[1:]
        if function == 'COUNT':
            return True
        return function in {'MIN', 'MAX', 'CAST'} and args and _nonnull_expression(args[0], model, schema)
    if tree[0] == 'case':
        return _nonnull_expression(tree[2], model, schema) and _nonnull_expression(tree[3], model, schema)
    if tree[0] == 'sequence':
        items = tree[1]
        if len(items) == 3 and items[0][0] == 'name' and items[1] == ('token', '.') and items[2][0] == 'property':
            binding, prop = items[0][1], items[2][1]
            labels = model['nodes'].get(binding)
            if labels is None:
                edge = next((e for e in model['edges'] if e['name'] == binding), None)
                labels = sorted({triple[0] for triple in schema.types(edge['types'])}) if edge else []
            declared = schema.constraints.get('non_null_properties', {})
            return bool(labels) and binding in model['nonnull'] and all(
                prop in declared.get(label, []) or schema.primary.get(label) == [prop] for label in labels)
        items = _property_atoms(items)
        if items and all(item[0] == 'token' and item[1] in {'+', '-', '*', '/'} or
                         _nonnull_expression(item, model, schema) for item in items):
            return True
    return False


def _optional_scalar(tree, model, schema, *, missing):
    """Reduce one optional branch without reassociating aggregate arithmetic."""
    if tree[0] == 'name':
        return ('keyword', 'NULL') if missing and tree[1] not in model['nonnull'] else tree
    if tree[0] == 'case':
        condition = _optional_scalar(tree[1], model, schema, missing=missing)
        value = _constant_expression(condition)
        if value is not _UNKNOWN:
            return _optional_scalar(tree[2] if value is True else tree[3], model, schema, missing=missing)
        return ('case', condition, *(_optional_scalar(branch, model, schema, missing=missing) for branch in tree[2:]))
    if tree[0] == 'call':
        function, args = tree[1:]
        values = tuple(_optional_scalar(arg, model, schema, missing=missing) for arg in args)
        if missing and function == 'CAST' and values and values[0] == ('keyword', 'NULL'):
            return values[0]
        if missing and len(values) == 1:
            if function == 'COUNT' and values[0] == ('keyword', 'NULL'):
                return ('token', '0')
            if function in {'SUM', 'MIN', 'MAX'}:
                return values[0]  # There is exactly one NULL-extended row.
            if function == 'CAST' and values[0] == ('keyword', 'NULL'):
                return values[0]
        return ('call', function, values)
    if tree[0] == 'sequence':
        items = tree[1]
        if len(items) in (3, 4) and items[1:] in (
                (('keyword', 'IS'), ('keyword', 'NULL')),
                (('keyword', 'IS'), ('keyword', 'NOT'), ('keyword', 'NULL'))):
            child = _optional_scalar(items[0], model, schema, missing=missing)
            nonnull = child != ('keyword', 'NULL') and _nonnull_expression(child, model, schema)
            if child == ('keyword', 'NULL') or nonnull:
                truth = nonnull if len(items) == 4 else not nonnull
                return ('keyword', 'TRUE' if truth else 'FALSE')
        # COUNT(non-NULL witness) is positive on the mandatory matched branch.
        if not missing and len(items) == 3 and items[1] == ('token', '='):
            for count, zero in ((items[0], items[2]), (items[2], items[0])):
                if (count[0] == 'call' and count[1] == 'COUNT' and len(count[2]) == 1 and
                        _constant_expression(zero) == 0 and _nonnull_expression(count[2][0], model, schema)):
                    return ('keyword', 'FALSE')
        if missing and len(items) == 3 and items[0][0] == 'name' and items[1] == ('token', '.') and items[2][0] == 'property':
            if items[0][1] not in model['nonnull']:
                return ('keyword', 'NULL')
        if missing:
            items = _property_atoms(items)
        reduced = sequence(tuple(_optional_scalar(item, model, schema, missing=missing) for item in items))
        if missing and _constant_expression(reduced) is None:
            return ('keyword', 'NULL')
        return reduced
    return tree


def optional_default_counterpart(model, schema, contract):
    """Turn a complete optional producer into its matched source plus default.

    This is an audit rule, never a candidate transformation. A stored NULL from
    a real match remains distinct from an absent group; nullable MIN inputs
    therefore do not silently satisfy a non-NULL sentinel contract.
    """
    optional = {e['optional'] for e in model['edges'] if e['optional']}
    if (contract['kind'] != 'edge' or len(optional) != 1 or len(model['values']) != 1 or
            len(contract['columns']) != 1 or len(model['groups']) != 1 or model['filters']):
        return None
    mandatory = [e for e in model['edges'] if not e['optional']]
    if (len(mandatory) != 1 or mandatory[0]['types'] != [contract['relationship_type']] or
            not mandatory[0]['directed'] or mandatory[0]['bounds'] != (1, 1) or
            (mandatory[0]['source'], mandatory[0]['target']) != tuple(model['keys'])):
        return None
    column = contract['columns'][0]['name']
    if column not in contract['default_values']:
        return None
    default = _constant_expression(_optional_scalar(model['values'][0], model, schema, missing=True))
    if default is _UNKNOWN or default != contract['default_values'][column]:
        return None
    matched = copy.deepcopy(model)
    for edge in matched['edges']:
        edge['optional'] = 0
        matched['nonnull'].add(edge['name'])
    matched['nonnull'].update(matched['nodes'])
    matched['values'] = [_optional_scalar(value, matched, schema, missing=False) for value in matched['values']]
    return matched, default


def canonical(model, schema, *, normalize_large_bounds=True):
    """Exact graph isomorphism over small definitions, with named conditions."""
    keys = model['keys']
    groups = defaultdict(list)
    for name, labels in model['nodes'].items():
        if name not in keys:
            groups[tuple(labels)].append(name)
    count = 1
    choices = []
    for labels, names in sorted(groups.items()):
        count *= factorial(len(names))
        if count > 10000:
            raise Unsupported('Graph-isomorphism audit limit exceeded')
        options = list(permutations(names))
        choices.append(options)
    best = None
    for selected in product(*choices):
        order = list(keys) + [name for block in selected for name in block]
        names = {name: 'n' + str(i) for i, name in enumerate(order)}
        conditions = list(model['conditions'])
        unique_recursive_keys = recursive_key_uniqueness(model, schema)
        if unique_recursive_keys:
            conditions.extend(unique_recursive_keys)
        edges = []
        for edge in model['edges']:
            source, target = edge['source'], edge['target']
            bounds = edge['bounds']
            if normalize_large_bounds and (bounds[1] is None or bounds[1] >= 4294967295) and bounds != (1, 1):
                if bounds[1] is not None:
                    conditions.append('all_relevant_path_lengths_at_most:' + str(bounds[1]))
                bounds = (bounds[0], 'unbounded')
            endpoints = (names[source], names[target])
            if not edge['directed']:
                endpoints = tuple(sorted(endpoints))
            types = schema.types(edge['types'], model['nodes'][source], model['nodes'][target], edge['bounds'] != (1, 1))
            edges.append((endpoints, types, bounds, edge['directed'], edge['optional'], edge['name']))
        edges.sort(key=lambda e: json.dumps(e[:-1], sort_keys=True))
        if len({json.dumps(e[:-1]) for e in edges}) != len(edges):
            raise Unsupported('Parallel identical pattern edges require a separate relationship-identity permutation proof')
        names.update({edge[-1]: 'e' + str(i) for i, edge in enumerate(edges)})

        def rewrite(tree):
            kind = tree[0]
            if kind == 'name':
                return ('name', names.get(tree[1], tree[1]))
            if kind == 'call':
                fn, args = tree[1], tree[2]
                # The history renderer uses CAST while manual sources often
                # use TIMESTAMP. Normalize only closed, timezone-free literals;
                # retain the complete time and microseconds in the proof.
                stamp = (args[0] if fn == 'TIMESTAMP' and len(args) == 1 else
                         args[0] if fn == 'CAST' and len(args) == 2 and
                         args[1] == ('literal', 'TIMESTAMP') else None)
                if (stamp and stamp[0] == 'literal' and isinstance(stamp[1], str)
                        and re.fullmatch(r'\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?', stamp[1])):
                    try:
                        return ('timestamp_literal', datetime.fromisoformat(stamp[1]).isoformat(timespec='microseconds'))
                    except ValueError:
                        pass
                if fn == 'COUNT' and len(args) == 1:
                    argument = args[0]
                    if argument == ('token', '*') or argument[0] == 'name' and argument[1] in model['nonnull']:
                        return ('count_rows',)
                    if argument[0] == 'sequence' and len(argument[1]) == 2 and argument[1][0] == ('keyword', 'DISTINCT') and argument[1][1][0] == 'name':
                        premise = distinct_edge_condition(model, argument[1][1][1], schema)
                        if premise is not None:
                            conditions.extend(premise)
                            return ('count_rows',)
                if fn == 'SUM' and args == (('token', '1'),):
                    return ('count_rows',)
                return ('call', fn, tuple(rewrite(a) for a in args))
            if kind == 'sequence':
                return ('sequence', tuple(rewrite(t) for t in tree[1]))
            if kind == 'case':
                return ('case', *(rewrite(t) for t in tree[1:]))
            return tree

        def grouping(value):
            try:
                return ('name', names[key_origin(value, model, schema)])
            except Unsupported:
                return rewrite(value)
        values = [rewrite(value) for value in model['values']]
        graph = {'nodes': [(names[n], sorted(model['nodes'][n])) for n in order],
                 'edges': [edge[:-1] for edge in edges], 'keys': [names[k] for k in keys],
                 'filters': [(stage, optional, rewrite(e)) for stage, optional, e in model['filters']],
                 'groups': [sorted(set(json.dumps(grouping(e)) for e in group)) for group in model['groups']],
                 'distinct': False if unique_recursive_keys else model['distinct']}
        payload = json.dumps([graph, sorted(set(map(lambda v: json.dumps(v, sort_keys=True), values)))], sort_keys=True)
        row = {'graph': graph, 'values': values, 'conditions': sorted(set(conditions)),
               'binding_map': names, 'key_labels': [model['nodes'][k] for k in keys]}
        if best is None or payload < best[0]:
            best = payload, row
    return best[1]


def recipe(expected, actual, contract, candidate, inlined=()):
    actual_values = [digest(value) for value in actual['values']]
    columns = []
    for index, value in enumerate(expected['values']):
        key = digest(value)
        matches = [i for i, other in enumerate(actual_values) if other == key]
        if not matches:
            return None
        matches = [i for i in matches if candidate['columns'][i].get('type', '').upper() == contract['columns'][index]['type']]
        if not matches:
            return None
        columns.append({'manual_column': contract['columns'][index]['name'],
                        'automatic_expression': 'value_' + str(matches[0]),
                        'automatic_column_index': matches[0], 'normalized_expression_sha256': key,
                        'manual_default': contract['defaults'].get(contract['columns'][index]['name']),
                        'manual_default_cypher': contract['default_cypher'].get(contract['columns'][index]['name']),
                        'manual_default_value': contract['default_values'].get(contract['columns'][index]['name'])})
    extra = sorted(set(actual_values) - {digest(value) for value in expected['values']})
    if extra:
        return None
    return {'keys': [{'manual_key_position': i, 'automatic_key_position': i,
                      'automatic_projection': 'key_' + str(i), 'labels': labels}
                     for i, labels in enumerate(expected['key_labels'])],
            'columns': columns, 'manual_defaults': contract['defaults'], 'manual_default_values': contract['default_values'],
            'carrier': {'kind': contract['kind'], 'relationship_type': contract['relationship_type']},
            'dependency_inline_boundary': list(inlined),
            'manual_retained_dependencies': contract['dependencies'],
            'automatic_source_sha256': text_digest(candidate['source_query']),
            'scope': 'Compare materialized values on the complete typed key domain, applying each arm\'s declared missing-key/default policy; this mapping is not execution evidence'}


def source_counterparts(unit, contract, candidates, parsed, enumeration, schema):
    """Trace an automatic full-prefix result to the actual declared producer.

    Ownership locates a possible source; complete parsed source equality is
    still required. This never proves equality to a different manual formula.
    """
    matches = []
    for query in enumeration.get('input', {}).get('queries', []):
        if query.get('role') != 'computation_source' or not set(query.get('templates', [])) & set(unit.get('owners', [])):
            continue
        for projection in query.get('computation_source_spec', {}).get('catalog_projections', []):
            if projection.get('relationship_type') != contract['relationship_type'] or len(contract['columns']) != 1:
                continue
            if projection.get('key_columns') != list(range(contract['key_count'])) or projection.get('value_column') != contract['key_count']:
                continue
            try:
                original = canonical(parse_source(query['cypher'], contract['key_count'], schema), schema)
            except (Unsupported, ValueError, KeyError):
                continue
            for candidate in candidates:
                normalized = parsed.get(candidate['id'], {}).get('canonical')
                if normalized and normalized['graph'] == original['graph'] and normalized['values'] == original['values']:
                    storage = candidate['storage']
                    if storage.get('kind') != contract['kind'] or storage.get('relationship_type') != contract['relationship_type']:
                        continue
                    if len(candidate['columns']) != 1 or candidate['columns'][0].get('type') != contract['columns'][0]['type']:
                        continue
                    matches.append({'automatic_id': candidate['id'], 'definition_status': 'conditional',
                        'conditions': ['manual_formula_and_defaults_equal_full_original_producer_on_complete_domain'],
                        'evidence': {'rule': 'exact_parsed_full_producer_counterpart', 'producer_query_id': query['id'],
                                     'producer_query_sha256': text_digest(query['cypher']),
                                     'manual_formula_equivalence': 'not_proved'},
                        'comparison_recipe': {'keys': [{'manual_key_position': i, 'automatic_key_position': i,
                            'automatic_projection': 'key_' + str(i), 'labels': labels} for i, labels in enumerate(original['key_labels'])],
                            'columns': [{'manual_column': contract['columns'][0]['name'], 'automatic_expression': 'value_0',
                                         'automatic_column_index': 0, 'manual_default': contract['defaults'].get(contract['columns'][0]['name']),
                                         'manual_default_cypher': contract['default_cypher'].get(contract['columns'][0]['name']),
                                         'manual_default_value': contract['default_values'].get(contract['columns'][0]['name'])}],
                            'manual_defaults': contract['defaults'], 'manual_default_values': contract['default_values'],
                            'carrier': {'kind': contract['kind'], 'relationship_type': contract['relationship_type']},
                            'dependency_inline_boundary': [], 'manual_retained_dependencies': contract['dependencies'],
                            'automatic_source_sha256': text_digest(candidate['source_query']),
                            'scope': 'Counterpart comparison only; complete manual-vs-original weight equality remains unproved'}})
    return matches


def audit_coverage(manual, enumeration, schema_data, *, plans=None):
    schema = Schema(schema_data, enumeration.get('input', {}).get('constraints'))
    candidates = enumeration['candidates']
    if len({c['id'] for c in candidates}) != len(candidates):
        raise ValueError('Duplicate automatic candidate identities')
    units = {u['id']: u for u in manual['candidates']}
    if len(units) != len(manual['candidates']):
        raise ValueError('Duplicate manual candidate identities')
    parsed = {}
    for candidate in candidates:
        try:
            model = parse_source(candidate['source_query'], len(candidate['keys']), schema)
            nodes = {n['binding']: n['labels'] for n in candidate['nodes']}
            if [nodes[key] for key in candidate['keys']] != [model['nodes'][key] for key in model['keys']]:
                raise Unsupported('Declared key domains differ from the actual source projections')
            if len(model['values']) != len(candidate['columns']):
                raise Unsupported('Declared columns differ from actual source projections')
            parsed[candidate['id']] = {'model': model, 'canonical': canonical(model, schema)}
        except (Unsupported, ValueError, KeyError, IndexError) as error:
            parsed[candidate['id']] = {'unsupported': str(error)}
    rows = []
    for unit in manual['candidates']:
        row = {'manual_id': unit['id'], 'manual_build_sha256': text_digest(unit['build_statement']),
               'definition_exists': 'unknown', 'matches': [], 'near_matches': [], 'known_gaps': [],
               'read_plan_exists': False, 'read_use_proposals': [],
               'read_plan_status': 'not_checked' if plans is None else 'not_found_in_supplied_plans',
               'execution_validated': False, 'execution_validation_status': 'not_checked',
               'execution_validation_scope': 'Neither binding, producer provenance nor structural matching is an execution certificate'}
        rows.append(row)
        try:
            contract = manual_contract(unit, schema)
            model = parse_source(unwrap_fill(unit), contract['key_count'], schema)
            if contract.get('presence_protocol'):
                if model['values'][-1:] != [('keyword', 'TRUE')]:
                    raise Unsupported('Validated presence projection is not literal true in parsed source')
                model['values'].pop()
            if len(model['values']) != len(contract['columns']):
                raise Unsupported('Manual FILL output differs from declared schema columns')
            model, inlined = inline_dependencies(model, unit, units, schema)
            expected = canonical(model, schema)
            row['manual_contract'] = contract
            row['normalized_manual_definition_sha256'] = digest(expected)
            for candidate in candidates:
                data = parsed[candidate['id']]
                if 'canonical' not in data:
                    continue
                actual, storage = data['canonical'], candidate['storage']
                same_carrier = storage['kind'] == contract['kind'] and (contract['kind'] != 'edge' or storage.get('relationship_type') == contract['relationship_type'])
                if same_carrier and actual['graph'] == expected['graph']:
                    mapping = recipe(expected, actual, contract, candidate, inlined)
                    if mapping is not None:
                        conditions = sorted(set(expected['conditions'] + actual['conditions']))
                        if contract['defaults']:
                            conditions.append('automatic_read_preserves_manual_missing_key_defaults_and_group_presence')
                        if contract['kind'] != 'derived_edge' and not model['groups']:
                            conditions.append('source_has_at_most_one_row_per_storage_key')
                        row['matches'].append({'automatic_id': candidate['id'],
                            'definition_status': 'conditional' if conditions else 'proved', 'conditions': conditions,
                            'evidence': {'rule': 'parsed_graph_carrier_domain_expression_isomorphism',
                                         'automatic_source_sha256': text_digest(candidate['source_query']),
                                         'source_binding_status': candidate.get('validation', {}).get('source_binding', 'unknown'),
                                         'canonical_graph_sha256': digest(actual['graph'])},
                            'comparison_recipe': mapping})
                    else:
                        common = set(map(digest, expected['values'])) & set(map(digest, actual['values']))
                        if common:
                            row['near_matches'].append({'automatic_id': candidate['id'],
                                'gap': 'missing_joint_columns_or_extra_storage',
                                'matched_scalar_count': len(common),
                                'required_independent_scalar_count': len(set(map(digest, expected['values']))),
                                'automatic_independent_scalar_count': len(set(map(digest, actual['values']))),
                                'evidence': 'Same parsed source/key/carrier, but no complete type-compatible column map without extra independently stored values'})
                if same_carrier:
                    totalized = optional_default_counterpart(data['model'], schema, contract)
                    if totalized is not None:
                        matched, default = totalized
                        normalized = canonical(matched, schema)
                        mapping = recipe(expected, normalized, contract, candidate, inlined) if normalized['graph'] == expected['graph'] else None
                        if mapping is not None:
                            conditions = set(expected['conditions'] + normalized['conditions'])
                            involved_types = {label for labels in matched['nodes'].values() for label in labels}
                            involved_types.update(triple[0] for edge in matched['edges'] for triple in schema.types(edge['types']))
                            for label, properties in schema.constraints.get('non_null_properties', {}).items():
                                if label in involved_types:
                                    conditions.add('declared_non_null_properties:' + label + ':' + ','.join(sorted(properties)))
                            row['matches'].append({'automatic_id': candidate['id'],
                                'definition_status': 'conditional' if conditions else 'proved',
                                'conditions': sorted(conditions),
                                'evidence': {'rule': 'parsed_optional_producer_matched_groups_and_exact_default',
                                             'automatic_source_sha256': text_digest(candidate['source_query']),
                                             'source_binding_status': candidate.get('validation', {}).get('source_binding', 'unknown'),
                                             'matched_canonical_graph_sha256': digest(normalized['graph']),
                                             'proved_missing_group_value': default,
                                             'manual_formula_equivalence': 'proved_under_listed_structural_conditions'},
                                'comparison_recipe': mapping})
                # A broader key domain is computational overlap, never an
                # independently selectable single-domain budget atom.
                if contract['kind'] == 'vertex' and storage['kind'] == 'vertex' and len(model['keys']) == 1:
                    narrowed = copy.deepcopy(data['model'])
                    target = narrowed['keys'][0]
                    required, available = set(model['nodes'][model['keys'][0]]), set(narrowed['nodes'][target])
                    if required < available:
                        narrowed['nodes'][target] = sorted(required)
                        narrowed = canonical(narrowed, schema)
                        if narrowed['graph'] == expected['graph'] and recipe(expected, narrowed, contract, candidate, inlined):
                            row['near_matches'].append({'automatic_id': candidate['id'], 'gap': 'missing_independent_key_domain',
                                'required_labels': sorted(required), 'available_labels': sorted(available),
                                'evidence': 'Exact source match only after narrowing the independently stored automatic key domain'})
                if contract['kind'] == 'edge' and storage['kind'] == 'derived_edge':
                    unrestricted = copy.deepcopy(model)
                    carrier = [e for e in unrestricted['edges'] if e['types'] == [contract['relationship_type']]
                               and (e['source'], e['target']) == tuple(unrestricted['keys']) and e['bounds'] == (1, 1) and e['directed']]
                    if len(carrier) == 1:
                        unrestricted['edges'].remove(carrier[0])
                        unbound = canonical(unrestricted, schema)
                        if unbound['graph'] == actual['graph'] and set(map(digest, unbound['values'])) & set(map(digest, actual['values'])):
                            row['near_matches'].append({'automatic_id': candidate['id'], 'gap': 'missing_same_carrier_shared_unit',
                                'required_carrier': contract['relationship_type'], 'available_carrier': 'derived_edge',
                                'matched_scalar_count': len(set(map(digest, unbound['values'])) & set(map(digest, actual['values']))),
                                'required_independent_scalar_count': len(set(map(digest, unbound['values']))),
                                'evidence': 'Parsed source overlap requires removing the physical carrier guard; it is not the same materialized key domain'})
            if not row['matches']:
                row['matches'] = source_counterparts(unit, contract, candidates, parsed, enumeration, schema)
            if row['matches']:
                row['definition_exists'] = 'proved' if any(m['definition_status'] == 'proved' for m in row['matches']) else 'conditional'
            elif row['near_matches']:
                row['definition_exists'] = 'missing'
                row['known_gaps'] = sorted({match['gap'] for match in row['near_matches']})
            else:
                row['definition_exists'] = 'unknown'
                row['reason'] = 'No equivalent definition established by the supported structural rules; absence is not inferred from keywords'
        except (Unsupported, ValueError, KeyError, IndexError) as error:
            row['reason'] = str(error)
        matched = {m['automatic_id'] for m in row['matches']}
        by_id = {c['id']: c for c in candidates}
        for use in enumeration.get('uses', []):
            for index, cid in enumerate(use.get('candidate_ids', [])):
                if cid in matched and index < len(use.get('definitions', [])) and use['definitions'][index] == by_id[cid]['definition_key'] and index < len(use.get('reads', [])):
                    row['read_use_proposals'].append({'automatic_id': cid, 'source': use.get('source'),
                                                    'scope': use.get('scope'), 'read_sha256': digest(use['reads'][index]),
                                                    'status': 'enumerated_proposal_not_complete_query_validation'})
        # Optional explicit plan artifacts are existence evidence only. They
        # cannot establish semantic equivalence or measured execution by flags.
        jobs = {j['id']: j for j in (plans or {}).get('jobs', [])}
        row['complete_read_plan_proposals'] = []
        for plan in (plans or {}).get('pending_plans', []):
            physical_definitions = {cid.removesuffix('-native').removesuffix('-rows')
                                    for cid in plan.get('requires', [])}
            if not matched.intersection(physical_definitions):
                continue
            components = plan.get('evidence', {}).get('components', [])
            if components and all(c.get('job_id') in jobs and jobs[c['job_id']].get('cypher') for c in components):
                row['complete_read_plan_proposals'].append({'id': plan.get('id'), 'requires': plan['requires'],
                    'query_sha256': [text_digest(jobs[c['job_id']]['cypher']) for c in components],
                    'status': 'explicit_complete_text_exists_execution_unverified'})
        row['read_plan_exists'] = bool(row['complete_read_plan_proposals'])
        if row['read_plan_exists']:
            row['read_plan_status'] = 'complete_text_exists_execution_unverified'
    counts = Counter(row['definition_exists'] for row in rows)
    return {'format': 'manual_candidate_coverage_audit_v1', 'manual_units': len(rows), 'automatic_candidates': len(candidates),
        'inputs': {'manual_catalog_sha256': digest(manual), 'enumeration_sha256': digest(enumeration), 'schema_sha256': digest(schema_data)},
        'definition_status_counts': dict(counts), 'known_gap_units': sum(bool(r['known_gaps']) for r in rows),
        'strict_subset_proved': bool(rows) and all(r['definition_exists'] == 'proved' for r in rows),
        'read_plan_units': sum(r['read_plan_exists'] for r in rows), 'execution_validated_units': 0,
        'automatic_pool_mutated': False, 'manual_definitions_used_only_as_test_expectations': True,
        'unsupported_automatic_sources': {cid: data['unsupported'] for cid, data in parsed.items() if 'unsupported' in data},
        'scope': 'Original manual build units; logical counterparts do not erase physical domains, default semantics, retained build dependencies or extra storage',
        'rows': rows}


def markdown(report):
    lines = ['# Per-item coverage acceptance of the manual indexes', '',
        f"Manual build units: {report['manual_units']}; automatic candidates: {report['automatic_candidates']}; known gaps: {report['known_gap_units']}.",
        'strict_subset_proved=' + str(report['strict_subset_proved']).lower() + '. conditional marks conditions still to verify, not proven equivalence or a measured pass.', '',
        '| Manual unit | Definition status | Automatic counterpart | Complete read plan | Execution check | Gap / condition |', '|---|---|---|---|---|---|']
    for row in report['rows']:
        conditions = sorted({c for m in row['matches'] for c in m['conditions']})
        notes = row['known_gaps'] or conditions or [row.get('reason', '')]
        lines.append('| ' + ' | '.join([row['manual_id'], row['definition_exists'],
            ', '.join(m['automatic_id'] for m in row['matches']) or '—',
            row.get('read_plan_status', str(row['read_plan_exists']).lower()), 'not_checked', '; '.join(notes)]) + ' |')
    lines += ['', 'audit.json keeps the per-column comparison recipe, key order/labels, defaults, dependency inlining boundary, source hashes and abstract read suggestions.',
              'The original manual definitions serve only as test expectations; this checker generates no candidates and connects to no database.', '']
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enumeration', required=True, type=Path)
    parser.add_argument('--manual-catalog', type=Path)
    parser.add_argument('--schema', type=Path)
    parser.add_argument('--plans', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--require-all', choices=['definition', 'read_plan', 'execution'])
    parser.add_argument('--allow-conditional', action='store_true', help='For definition exit status only; does not change strict_subset_proved')
    args = parser.parse_args(argv)
    enumeration = json.loads(args.enumeration.read_text())
    manual = json.loads(args.manual_catalog.read_text()) if args.manual_catalog else make_catalog()
    schema_path = args.schema or Path(enumeration['input']['schema'])
    declared_schema_hash = enumeration.get('input', {}).get('schema_sha256')
    if declared_schema_hash and hashlib.sha256(schema_path.read_bytes()).hexdigest() != declared_schema_hash:
        parser.error('Schema file differs from the enumerated source schema hash')
    schema = yaml.safe_load(schema_path.read_text())
    plans = json.loads(args.plans.read_text()) if args.plans else None
    report = audit_coverage(manual, enumeration, schema, plans=plans)
    report['input_files'] = {'enumeration': str(args.enumeration.resolve()),
                            'manual_catalog': str(args.manual_catalog.resolve()) if args.manual_catalog else 'make_catalog_checked_in_sources',
                            'schema': str(schema_path.resolve()),
                            'plans': str(args.plans.resolve()) if args.plans else None}
    args.output.mkdir(parents=True, exist_ok=True)
    write_atomic(args.output / 'audit.json', json.dumps(report, indent=2, ensure_ascii=False) + '\n')
    write_atomic(args.output / 'report.md', markdown(report))
    print(json.dumps({k: report[k] for k in ('manual_units', 'automatic_candidates', 'definition_status_counts', 'known_gap_units', 'strict_subset_proved')}, indent=2))
    if args.require_all:
        allowed = {'proved', 'conditional'} if args.allow_conditional else {'proved'}
        passed = all(row['definition_exists'] in allowed if args.require_all == 'definition'
                     else row['read_plan_exists'] if args.require_all == 'read_plan'
                     else row['execution_validated'] for row in report['rows'])
        return 0 if report['rows'] and passed else 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
