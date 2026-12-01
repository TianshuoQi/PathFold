"""Additional, read-only LSQB COUNT proofs over actual generated definitions.

The original checker accepts only a literal ``id`` primary key and separate
MATCH clauses. This adapter parses the complete source/FILL first, verifies
schema-derived key names, and normalizes these two spelling differences for
that checker. It never changes a query sent to production. Unknown syntax,
predicates, OPTIONAL, DISTINCT and composite keys fail closed.
"""
from __future__ import annotations

import argparse
from collections import Counter
import copy
import hashlib
import json
from pathlib import Path

import yaml

from .count_graph_semantics import (
    CountSourceError, _Parser, _node, _require, _schema_primary_keys,
    exact_graph_isomorphism, validate_count_candidate,
)
from .verify_bound_count_semantics import (
    Unproved, Verifier, prove_final_count_normalization, require, state_key,
    statement_state, table_names, verify_logical,
)


def query(parser):
    """A complete list of independent, typed, mandatory one-edge patterns."""
    nodes, edges, identifiers = {}, [], set()
    while parser.optional('MATCH'):
        while True:
            left = _node(parser, nodes)
            incoming = parser.optional('<-')
            if not incoming:
                parser.take('-')
            parser.take('[')
            uid = parser.name()
            parser.take(':')
            label = parser.name()
            parser.take(']')
            outgoing = parser.optional('->')
            if not outgoing:
                parser.take('-')
            right = _node(parser, nodes)
            _require(not (incoming and outgoing) and uid not in identifiers,
                     'Repeated relationship identity or two arrowheads')
            identifiers.add(uid)
            edges.append(dict(uid=uid, src=right if incoming else left,
                dst=left if incoming else right, types=(label,), directed=incoming or outgoing))
            if not parser.optional(','):
                break
    _require(edges and not identifiers.intersection(nodes), 'Missing edges or conflicting identities')
    parser.take('RETURN')
    projections = []
    while True:
        if parser.optional('TRUE'):
            item = dict(kind='literal', value=True)
        elif parser.optional('COUNT'):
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


def parse_source(text):
    parser = _Parser(text)
    graph, projections = query(parser)
    parser.optional(';')
    parser.end()
    return graph, projections


def quoted(name):
    return '`' + name.replace('`', '``') + '`'


def render_source(graph, projections):
    def node(uid):
        return '(' + quoted(uid) + ':' + quoted(graph['nodes'][uid][0]) + ')'
    clauses = ['MATCH ' + node(e['src']) + '-[' + quoted(e['uid']) + ':' + quoted(e['types'][0]) +
               ']' + ('->' if e['directed'] else '-') + node(e['dst']) for e in graph['edges']]
    outputs = []
    for p in projections:
        value = 'COUNT(*)' if p['kind'] == 'count' else quoted(p['binding'])
        if p['kind'] == 'property':
            value += '.' + quoted(p['property'])
        if 'alias' in p:
            value += ' AS ' + quoted(p['alias'])
        outputs.append(value)
    return '\n'.join(clauses) + '\nRETURN ' + ', '.join(outputs)


def unit_source(graph, key, schema):
    """Prove at most one matching source row per key from typed multiplicities."""
    _require(schema is not None, 'Boolean presence needs explicit schema multiplicity evidence')
    tables = {r['type_name']:r for r in schema['schema']['edge_types']}
    bound, pending, evidence = {key}, list(graph['edges']), []
    while pending:
        progress = False
        for edge in list(pending):
            _require(len(edge['types']) == 1 and edge['directed'],
                     'Presence source requires single-type directed edges')
            left, right = graph['nodes'][edge['src']][0], graph['nodes'][edge['dst']][0]
            table = tables.get(edge['types'][0], {})
            pairs = [p for p in table.get('vertex_type_pair_relations', [])
                     if (p['source_vertex'],p['destination_vertex']) == (left,right)]
            _require(len(pairs) == 1, 'Presence source has ambiguous or missing typed domain')
            relation = pairs[0]['relation']
            forward = edge['src'] in bound and relation in ('MANY_TO_ONE','ONE_TO_ONE')
            reverse = edge['dst'] in bound and relation in ('ONE_TO_MANY','ONE_TO_ONE')
            if not (forward or reverse):
                continue
            bound.update((edge['src'],edge['dst']))
            pending.remove(edge)
            evidence.append(dict(relationship=edge['types'][0], source=left, destination=right,
                                 schema_multiplicity=relation, traversal='outgoing' if forward else 'incoming'))
            progress = True
        _require(progress, 'Presence source is not proved to have at most one row per key')
    _require(bound == set(graph['nodes']), 'Presence source has an independent unbound node')
    return evidence


def validate(candidate, build, primary_keys, schema=None):
    """Validate actual DDL/FILL; return a COUNT or a bag-preserving carrier."""
    try:
        _require(candidate['predicates'] == [] and len(build['branches']) == 1,
                 'Predicates or multiple physical branches are outside scope')
        graph, outputs = parse_source(candidate['source_query'])
        _require({n['binding']: tuple(n['labels']) for n in candidate['nodes']} == graph['nodes'],
                 'Declared nodes differ from the complete source')
        keys = candidate['keys']
        _require(len(set(keys)) == len(keys) and all(k in graph['nodes'] for k in keys),
                 'Repeated or unbound endpoint keys')
        branch = build['branches'][0]
        labels = [graph['nodes'][k][0] for k in keys]
        _require(branch['labels'] == labels, 'Physical endpoint order differs')
        _require(len(branch['ddl']) == 1 and build['commands'] == branch['ddl'] + [branch['fill']],
                 'Commands differ from the complete declared DDL/FILL')
        parser = _Parser(branch['fill'])
        parser.take('FILL')
        _require(parser.name() == branch['target'], 'Wrong FILL target')
        parser.take('(')
        properties = []
        if not parser.at(')'):
            properties.append(parser.name())
            while parser.optional(','):
                properties.append(parser.name())
        parser.take(')')
        parser.take('FROM')
        parser.take('(')
        fill_graph, fill_outputs = query(parser)
        parser.take(')')
        parser.optional(';')
        parser.end()
        _require(graph == fill_graph, 'Actual FILL source differs from the candidate source')
        if branch.get('presence_column') is not None:
            prop = branch['presence_column']
            _require(candidate['kind'] == 0 and candidate['columns'] == [] and
                     candidate['storage']['kind'] == 'vertex' and len(keys) == 1 and
                     branch['target'] == labels[0] and properties == [prop] and
                     branch['value_columns'] == [] and branch.get('presence_count_column') is None and
                     branch['endpoint_encoding'] == 'primary_keys', 'Unsupported presence storage')
            _require(len(primary_keys.get(labels[0], ())) == 1 and
                     outputs == [dict(kind='node',binding=keys[0],alias='key_0')] and
                     fill_outputs == [dict(kind='property',binding=keys[0],property=primary_keys[labels[0]][0]),
                                      dict(kind='literal',value=True)], 'Presence FILL must use the actual key and true')
            ddl = _Parser(branch['ddl'][0])
            ddl.take('ALTER');ddl.take('TABLE')
            _require(ddl.name() == branch['target'],'Wrong presence DDL target')
            for token in ('ADD','IF','NOT','EXISTS'):ddl.take(token)
            _require(ddl.name() == prop,'Wrong presence property')
            for token in ('BOOL','DEFAULT','FALSE'):ddl.take(token)
            ddl.optional(';');ddl.end()
            premise = unit_source(graph,keys[0],schema)
            return dict(id=candidate['id'],table=branch['target'],property=prop,storage_kind='presence',
                        keys=keys,**graph,complete_source=True,default_false=True,
                        at_most_one_source_row_evidence=premise,
                        source_query=candidate['source_query'],fill=branch['fill'])
        if candidate['kind'] == 0:
            _require(candidate['columns'] == [] and candidate['storage']['kind'] == 'derived_edge' and
                     len(keys) == 2 and not properties and branch['value_columns'] == [] and
                     branch['endpoint_encoding'] == 'typed_internal_graph_keys' and
                     branch.get('presence_count_column') is None,
                     'Not an endpoint-only bag-preserving relationship')
            _require(outputs == [dict(kind='node', binding=k, alias=f'key_{i}') for i,k in enumerate(keys)] and
                     fill_outputs == [dict(kind='node', binding=k) for k in keys],
                     'Bag carrier must project the exact ordered node identities without DISTINCT')
            ddl = _Parser(branch['ddl'][0])
            for token in ('CREATE', 'REL', 'TABLE', 'IF', 'NOT', 'EXISTS'):
                ddl.take(token)
            _require(ddl.name() == branch['target'], 'Wrong bag DDL target')
            ddl.take('(')
            ddl.take('FROM')
            _require(ddl.name() == labels[0], 'Wrong bag source type')
            ddl.take('TO')
            _require(ddl.name() == labels[1], 'Wrong bag destination type')
            ddl.take(')')
            ddl.optional(';')
            ddl.end()
            return dict(id=candidate['id'], table=branch['target'], storage_kind='bag_edge',
                        keys=keys, **graph, complete_source=True,
                        source_query=candidate['source_query'], fill=branch['fill'])
        _require(candidate['kind'] == 1 and 'INT64' in candidate['storage']['scalar_types'],
                 'Not a supported keyed COUNT candidate')
        for label in graph['nodes'].values():
            _require(len(primary_keys.get(label[0], ())) == 1,
                     'Source label does not have a verified single-column primary key')
        expected = [dict(kind='property', binding=k, property=primary_keys[graph['nodes'][k][0]][0]) for k in keys]
        expected.append(dict(kind='count'))
        _require(fill_outputs == expected, 'FILL endpoints are not the ordered schema primary keys')
        normalized_candidate, normalized_build = copy.deepcopy(candidate), copy.deepcopy(build)
        normalized_candidate['source_query'] = render_source(graph, outputs)
        # This field advertises storage capabilities, not actual column types.
        # The existing validator still checks the real column declaration/DDL.
        normalized_candidate['storage']['scalar_types'] = ['INT64']
        normalized_outputs = [dict(kind='property', binding=k, property='id') for k in keys] + [dict(kind='count')]
        normalized_fill = ('FILL ' + quoted(branch['target']) + '(' + ', '.join(map(quoted,properties)) + ') FROM (\n' +
                           render_source(graph, normalized_outputs) + '\n);')
        normalized_build['branches'][0]['fill'] = normalized_fill
        normalized_build['commands'][-1] = normalized_fill
        checked = validate_count_candidate(normalized_candidate, normalized_build,
            primary_keys={label: ('id',) for label in primary_keys})
        checked.update(source_query=candidate['source_query'], fill=branch['fill'],
            primary_key_by_label={label[0]: primary_keys[label[0]][0] for label in graph['nodes'].values()},
            source_contract='complete_typed_edge_list_schema_keyed_COUNT_star')
        checked.pop('primary_key', None)
        return checked
    except (KeyError, TypeError, IndexError) as error:
        raise CountSourceError('Malformed native carrier: ' + str(error)) from error


class NativeVerifier(Verifier):
    def __init__(self, definitions, schema):
        counts = {k:v for k,v in definitions.items() if v['storage_kind'] not in ('bag_edge','presence')}
        super().__init__(counts, schema)
        self.presence = {(v['table'],v['property']):v for v in definitions.values() if v['storage_kind'] == 'presence'}
        require(len(self.presence) == sum(v['storage_kind'] == 'presence' for v in definitions.values()),
                'Ambiguous presence ownership')
        self.bags = {v['table']:v for v in definitions.values() if v['storage_kind'] == 'bag_edge'}
        require(len(self.bags) == sum(v['storage_kind'] == 'bag_edge' for v in definitions.values()),
                'Ambiguous bag carrier ownership')
        require(not set(self.bags).intersection(self.carriers), 'Ambiguous count/bag carrier')

    def expand(self, state):
        state = copy.deepcopy(state)
        graph, replacements, evidence = state['graph'], [], []
        presence_evidence, retained_predicates = [], []
        for position, predicate in enumerate(state['predicates']):
            if predicate.get('kind') != 'PROPERTY' or predicate.get('type') != 'BOOL':
                retained_predicates.append(predicate)
                continue
            owner = predicate.get('owner_uid')
            entity = state['nodes'].get(owner)
            require(entity is not None and not predicate.get('children') and not predicate.get('unsupported'),
                    'Presence predicate is not a bound node property')
            tables = table_names(entity)
            definition = self.presence.get((tables[0],predicate['property'])) if len(tables) == 1 else None
            require(definition is not None and sorted(predicate['table_ids']) == sorted(entity['table_ids']),
                    'Boolean predicate is not a checked unit-cardinality source')
            bindings = {definition['keys'][0]:owner}
            for node,labels in definition['nodes'].items():
                if node in bindings:
                    require(tuple(labels) == tuple(graph['nodes'][owner]), 'Wrong presence key domain')
                else:
                    fresh=f'@presence:{position}:node:{node}'
                    require(fresh not in graph['nodes'],'Presence source binding collision')
                    bindings[node]=fresh;graph['nodes'][fresh]=labels
            graph['edges'].extend(dict(e,uid=f'@presence:{position}:edge:{e["uid"]}',
                src=bindings[e['src']],dst=bindings[e['dst']]) for e in definition['edges'])
            presence_evidence.append(dict(candidate_id=definition['id'],owner_uid=owner,bindings=bindings,
                premise=definition['at_most_one_source_row_evidence']))
        state['predicates']=retained_predicates
        for edge in graph['edges']:
            definition = self.bags.get(edge['types'][0]) if len(edge['types']) == 1 else None
            if definition is None:
                replacements.append(edge)
                continue
            require(edge['directed'], 'Bag carrier must have an ordered endpoint scan')
            bindings = dict(zip(definition['keys'], (edge['src'],edge['dst'])))
            for node, labels in definition['nodes'].items():
                if node in bindings:
                    require(tuple(labels) == tuple(graph['nodes'][bindings[node]]), 'Wrong bag key domain')
                else:
                    fresh = f'@bag:{edge["uid"]}:node:{node}'
                    require(fresh not in graph['nodes'], 'Bag source binding collision')
                    graph['nodes'][fresh] = labels
                    bindings[node] = fresh
            for source in definition['edges']:
                replacements.append(dict(source, uid=f'@bag:{edge["uid"]}:edge:{source["uid"]}',
                                         src=bindings[source['src']], dst=bindings[source['dst']]))
            evidence.append(dict(candidate_id=definition['id'], owner_uid=edge['uid'], bindings=bindings))
        graph['edges'] = replacements
        expanded, proof = super().expand(state)
        proof['bag_expansions'] = evidence
        proof['boolean_presence_expansions'] = presence_evidence
        # These synthetic expansion edges are witnesses, not still-live source
        # relationships that a subsequent rewrite can consume.
        proof['residual_relationship_uids'] = [u for u in proof['residual_relationship_uids']
                                             if not u.startswith(('@bag:','@presence:'))]
        return expanded, proof


def prove(row, verifier):
    trace, base = row['bound_rewrite_trace'], row['baseline_bound_rewrite_trace']
    require(row.get('planned') and row.get('output_contract_preserved') and
            trace.get('version') == base.get('version') == 1 and
            not trace.get('capture_error') and not base.get('capture_error') and
            trace['before'] == base['before'], 'Incomplete or different original bound input')
    previous = statement_state(trace['before'])
    require(previous['aggregate']['kind'] == 'count' and not previous['predicates'],
            'Original is outside mandatory predicate-free COUNT scope')
    original = verifier.canonical_graph(previous['graph'])
    steps, consumed = [], set()
    for position, step in enumerate(trace['steps']):
        before, after = statement_state(step['before']), statement_state(step['after'])
        require(state_key(previous) == state_key(before), 'Missing sequential rewrite state')
        before_proof, after_proof = verifier.prove_state(before, original), verifier.prove_state(after, original)
        removed = set(before_proof['residual_relationship_uids']) - set(after_proof['residual_relationship_uids'])
        matched = [r['matched_query_uid'] for r in step['index']['source_pattern']['relationships']]
        require(removed and None not in matched and len(set(matched)) == len(matched) and
                removed == set(matched) and not consumed.intersection(removed),
                'Step does not consume exactly fresh disjoint original relationship occurrences')
        consumed |= removed
        steps.append(dict(position=position,index=step['index']['name'],removed=sorted(removed),
                          before=before_proof,after=after_proof))
        previous = after
    final = statement_state(trace['after'])
    normalization = None
    if state_key(final) != state_key(previous):
        normalization = prove_final_count_normalization(previous, final, verifier, original)
    proof = normalization['after'] if normalization else verifier.prove_state(final, original)
    used = set(proof['factor_counts']) | {r['candidate_id'] for r in proof['bag_expansions'] + proof['boolean_presence_expansions']}
    require(used <= set(row['catalog_candidate_ids']), 'Unregistered carrier')
    try:
        logical = verify_logical(row['structured_logical_plan'], final, verifier)
    except Unproved as error:
        logical = dict(status='not_proved',reason=str(error))
    return dict(status='bound_semantics_proved', steps=steps, final=proof, physical_plan=logical,
                observed_index_step_chain_complete=True,
                final_state_observed_in_last_index_step=normalization is None,
                independently_proved_final_normalization=normalization,
                source_applications_disjoint=True, arithmetic_scope='nonnegative counts with representable INT64 intermediates',
                materialization_scope='complete actual FILL definitions and current maintained contents',
                executes_queries=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--phase',default='selected-plans')
    args=parser.parse_args(argv)
    root=args.root.resolve()
    manifest=json.loads((root/'manifest.json').read_text())
    source=Path(manifest['source'])
    enumeration=json.loads((source/'plans/native-enumeration.json').read_text())
    builds=json.loads((source/'plans/native-builds.json').read_text())
    keys=_schema_primary_keys(enumeration)
    schema=yaml.safe_load((source/'prepare/schema.yaml').read_text())
    definitions, excluded = {}, {}
    for candidate in enumeration['candidates']:
        cid=candidate['id']
        _require(cid not in definitions and cid not in excluded,'Duplicate candidate id')
        try: definitions[cid]=validate(candidate,builds[cid],keys,schema)
        except CountSourceError as error: excluded[cid]=str(error)
    verifier=NativeVerifier(definitions,schema)
    output=root/'validation'/('native-count-'+args.phase)
    output.mkdir(exist_ok=True)
    rows=[]
    for checkpoint in sorted((root/args.phase/'catalogs').glob('*/completed.json')):
        folder=checkpoint.parent
        saved=json.loads(checkpoint.read_text())
        raw_bytes=(folder/'result.json').read_bytes()
        result_sha=hashlib.sha256(raw_bytes).hexdigest()
        if saved['engine_digest'] != manifest['engine_digest'] or saved['files_sha256']['result.json'] != result_sha:
            raise ValueError('Metadata engine or result changed: '+str(folder))
        raw=json.loads(raw_bytes)
        for row in raw['queries']:
            if row['id'] not in {'q1','q2','q3'}:continue
            try: proof=prove(row,verifier)
            except (Unproved,KeyError,TypeError,IndexError) as error: proof=dict(status='not_proved',reason=str(error))
            identity=folder.name+'-'+row['id']
            proof_bytes=(json.dumps(proof,indent=2)+'\n').encode()
            (output/(identity+'.json')).write_bytes(proof_bytes)
            rows.append(dict(query_id=row['id'],evidence=str(folder),proof=identity+'.json',
                result_sha256=result_sha,proof_sha256=hashlib.sha256(proof_bytes).hexdigest(),
                status=proof['status'],physical_plan=proof.get('physical_plan',{}).get('status'),reason=proof.get('reason')))
    summary=dict(checked_carriers=len(definitions),carrier_kinds=dict(Counter(d['storage_kind'] for d in definitions.values())),
        excluded=excluded,query_catalogs=len(rows),status_counts=dict(Counter(r['status'] for r in rows)),
        physical_status_counts=dict(Counter(r['physical_plan'] for r in rows)),rows=rows,
        scope='Q1-Q3 bound bag-count semantics; physical-plan proofs separate; no database opened',
        implementation_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        input_sha256={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in (
            source/'plans/native-enumeration.json',source/'plans/native-builds.json',source/'prepare/schema.yaml',
            source/'prepare/relationship-contracts.json',root/'manifest.json',
            Path(__file__).with_name('count_graph_semantics.py'),Path(__file__).with_name('verify_bound_count_semantics.py'))})
    (output/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
    print(json.dumps({k:v for k,v in summary.items() if k not in {'rows','excluded'}},indent=2))


if __name__ == '__main__':
    main()
