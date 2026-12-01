"""Identity carrier regression tests; integration calls compile-only metadata."""
import copy
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

from myscripts.estimate_bi_index_costs import Statistics, estimate_storage
from myscripts.index_native_cost_catalog import hypothetical_native_catalog
from myscripts.index_native_materialization import native_realizations, physical_realization
from myscripts.rewrite_index_query import render_query, signature
from selection.budget import estimate_candidates
from selection.check_automatic_rewrites import candidate_catalog


PROBE = Path(__file__).resolve().parents[2] / 'build/examples/cpp/check_index_rewrites'
PAIR_PRIMARY_KEYS = {label: 'id' for label in ('Country', 'City', 'Person', 'Message', 'Post', 'Comment')}


def property_expression(binding, name='id', datatype='INT64'):
    return dict(kind=2, binding=binding, name=name, type=datatype, nullable=False,
                children=[], cypher=f'`{binding}`.`{name}`')


def endpoint_fixture(recursive=False, scalar=False):
    labels = ['Source', 'Target'] if recursive else ['Source']
    pattern = ('(n1:Source:Target)-[e0:ParentSource|ParentTarget*0..]->(n0:Target)'
               if recursive else '(n1:Source)-[e0:Link]->(n0:Target)')
    columns = [dict(kind=0 if scalar else 5, type='INT64',
                    expression=property_expression('n0'))]
    if scalar:
        columns.append(dict(kind=0, type='STRING', expression=property_expression('n0', 'name', 'STRING')))
    source = 'MATCH ' + pattern + ' RETURN DISTINCT n1 AS key_0,n0.id AS value_0'
    if scalar:
        source += ',n0.name AS value_1'
    candidate = dict(id='I-endpoints', kind=0 if scalar else 4, definition_key='logical-endpoints',
        logical_definition_key='logical-endpoints', keys=['n1'], columns=columns,
        nodes=[dict(binding='n0', labels=['Target']), dict(binding='n1', labels=labels)],
        predicates=[], source_query=source, storage=dict(kind='vertex', unique_key=True,
            resolves_destination_id=not scalar, preserves_group_presence=True, preserves_null=True),
        validation=dict(semantic_proof='rule_checked_under_declared_contracts', source_binding='passed'))
    part = dict(nodes=[dict(binding='s', labels=labels), dict(binding='t', labels=['Target'])],
        relationships=[dict(binding='r', source=0, destination=1,
            types=['ParentSource', 'ParentTarget'] if recursive else ['Link'],
            directed=True, recursive=recursive, lower_bound=0 if recursive else 1,
            upper_bound=2**32 - 1 if recursive else 1)], input_bindings=[],
        clauses=[dict(nodes=[0, 1], relationships=[0], optional=False, predicates=[], bound_before=[])])
    use = dict(source='q/0/0', query_part_ref='q/0/0', query_part=part, scope='local',
        candidate_ids=[candidate['id']], definitions=[candidate['definition_key']],
        reads=[dict(bindings={'s': 'n1', 't': 'n0', 'r': 'e0'}, covered_relationships=[0],
                    optional=False, columns={f'value-{i}': i for i in range(len(columns))},
                    carriers=[0], match_predicates=[], no_match_projections={})],
        recoveries=[], remaining_relationships=[], remaining_filters=[], aliases={'s': 's', 't': 't'},
        outputs=[property_expression('s'), property_expression('t')], distinct=recursive)
    query = ('MATCH ' + pattern.replace('n1', 's').replace('n0', 't').replace('e0', 'r') +
             ' RETURN ' + ('DISTINCT ' if recursive else '') + 's.id AS source,t.id AS target')
    if scalar:
        query += ',t.name AS name'
        use['outputs'].append(property_expression('t', 'name', 'STRING'))
    enumeration = dict(candidates=[candidate], uses=[use], query_parts={'q/0/0': part},
                       input=dict(queries=[dict(id='q', cypher=query)]))
    return enumeration, query


def partial_fixture():
    source = ('MATCH (n0:Forum)-[e0:Contains]->(n1:Post), '
              '(n2:Comment)-[e1:Replies]->(n1:Post) '
              'RETURN DISTINCT n2 AS key_0,n1.id AS value_0,n0.id AS value_1')
    candidate = dict(id='I-partial', kind=4, definition_key='logical-two-destinations',
        keys=['n2'], nodes=[dict(binding=binding, labels=[label]) for binding, label in
            (('n0', 'Forum'), ('n1', 'Post'), ('n2', 'Comment'))], predicates=[],
        columns=[dict(kind=5, type='INT64', expression=property_expression(binding)) for binding in ('n1', 'n0')],
        source_query=source, storage=dict(kind='vertex', unique_key=True, resolves_destination_id=True,
            preserves_group_presence=True, preserves_null=True),
        validation=dict(semantic_proof='rule_checked_under_declared_contracts', source_binding='passed'))
    part = dict(nodes=[dict(binding=binding, labels=[label]) for binding, label in
        (('c', 'Comment'), ('p', 'Post'), ('f', 'Forum'))], input_bindings=[],
        relationships=[dict(binding='reply', source=0, destination=1, types=['Replies'], directed=True,
                            recursive=False, lower_bound=1, upper_bound=1),
                       dict(binding='contains', source=2, destination=1, types=['Contains'], directed=True,
                            recursive=False, lower_bound=1, upper_bound=1)],
        clauses=[dict(nodes=[0, 1, 2], relationships=[0, 1], optional=False, predicates=[], bound_before=[])])
    use = dict(source='q/0/0', query_part=part, scope='local', candidate_ids=['I-partial'],
        definitions=[candidate['definition_key']], aliases={'c': 'c', 'p': 'p', 'f': 'f'},
        reads=[dict(bindings={'c': 'n2', 'p': 'n1', 'f': 'n0', 'reply': 'e1', 'contains': 'e0'},
            covered_relationships=[0, 1], columns={'post': 0, 'forum': 1}, carriers=[0],
            optional=False, match_predicates=[], no_match_projections={})],
        recoveries=[], remaining_relationships=[], remaining_filters=[], distinct=False,
        outputs=[property_expression(binding) for binding in ('c', 'p', 'f')])
    query = ('MATCH (f:Forum)-[contains:Contains]->(p:Post), '
             '(c:Comment)-[reply:Replies]->(p:Post) RETURN c.id,p.id,f.id')
    return dict(candidates=[candidate], uses=[use], query_parts={'q/0/0': part},
                input=dict(queries=[dict(id='q', cypher=query)])), query


def pair_projection_fixture(*, chain=False, recursive=False, reverse=False, bounds=(0, 2**32 - 1)):
    labels = [('n0', ['Person']), ('n1', ['Post']), ('n2', ['Comment', 'Post'])] if recursive else [
        ('n0', ['Country']), ('n1', ['City']), ('n2', ['Person'])]
    if chain:
        labels.append(('n3', ['Message']))
    nodes = [dict(binding=binding, labels=names) for binding, names in labels]
    names = {binding: '(' + binding + ':' + ':'.join(names) + ')' for binding, names in labels}
    relations = [('e0', 'n1', 'n0', ['Creator'] if recursive else ['PartOf'], False),
                 ('e1', 'n2', 'n1', ['ReplyComment', 'ReplyPost'] if recursive else ['Located'], recursive)]
    if chain:
        relations.append(('e2', 'n3', 'n2', ['Creator'], False))
    keys = ['n2', 'n3'] if chain else ['n1', 'n2']
    if reverse:
        keys.reverse()
    patterns, relationships = [], []
    for binding, src, dst, types, rec in relations:
        bound_text = ('*' + str(bounds[0]) + '..' +
                      (str(bounds[1]) if bounds[1] < 2**32 - 1 else '')) if rec else ''
        patterns.append(names[src] + '-[' + binding + ':' + '|'.join(types) + bound_text + ']->' + names[dst])
        relationships.append(dict(binding=binding, source=int(src[1:]), destination=int(dst[1:]),
            types=types, directed=True, recursive=rec, path_semantics='WALK',
            lower_bound=bounds[0] if rec else 1, upper_bound=bounds[1] if rec else 1))
    body = 'MATCH ' + ', '.join(patterns)
    candidate = dict(id='I-pair-properties', kind=0, definition_key='logical-pair-properties',
        keys=keys, nodes=nodes, columns=[dict(kind=0, type='STRING',
            expression=property_expression('n0', 'name', 'STRING'))], predicates=[],
        source_query=body + ' RETURN ' + ', '.join(key + ' AS key_' + str(i) for i, key in enumerate(keys)) +
                     ', n0.name AS value_0',
        storage=dict(kind='derived_edge', unique_key=True, preserves_group_presence=True, preserves_null=True),
        validation=dict(semantic_proof='rule_checked_under_declared_contracts', source_binding='passed'))
    aggregates = []
    if recursive:
        for binding in ('n1', 'n2'):
            child = dict(kind=1, binding=binding, name='', children=[], cypher=binding, type='NODE', nullable=False)
            aggregates.append(dict(kind=5, binding='', name='COUNT', children=[child],
                cypher='COUNT(DISTINCT ' + binding + ')', type='INT64', nullable=False))
        outputs = [property_expression('n0', 'name', 'STRING'), *aggregates]
        query = body + ' RETURN n0.name, COUNT(DISTINCT n1) AS posts, COUNT(DISTINCT n2) AS replies'
    else:
        outputs = [property_expression(key) for key in keys] + [property_expression('n0', 'name', 'STRING')]
        query = body + ' RETURN ' + ', '.join(key + '.id' for key in keys) + ', n0.name'
    part = dict(nodes=copy.deepcopy(nodes), relationships=relationships, aggregates=aggregates,
        outputs=outputs, group_by=outputs[:1] if recursive else [], distinct=False, input_bindings=[],
        predicates=[], clauses=[dict(nodes=list(range(len(nodes))), relationships=list(range(len(relations))),
            optional=False, predicates=[], bound_before=[])])
    use = dict(source='q/0/0', query_part_ref='q/0/0', scope='local', candidate_ids=[candidate['id']],
        definitions=[candidate['definition_key']], aliases={n['binding']: n['binding'] for n in nodes},
        reads=[dict(bindings={binding: binding for binding in [*[n['binding'] for n in nodes],
                *[r['binding'] for r in relationships]]}, columns={'country-name': 0},
            covered_relationships=list(range(len(relations))), carriers=[0], optional=False,
            match_predicates=[], no_match_projections={})], recoveries=[], remaining_relationships=[],
        remaining_filters=[], outputs=outputs, group_by=part['group_by'], distinct=False)
    return dict(candidates=[candidate], uses=[use], query_parts={'q/0/0': part},
                input=dict(queries=[dict(id='q', cypher=query)])), query


def declared_schema():
    vertices = [dict(type_name=name, type_id=i, primary_keys=['id'], properties=[
        dict(property_id=0, property_name='id', property_type=dict(primitive_type='DT_SIGNED_INT64')),
        dict(property_id=1, property_name='name', property_type=dict(string=dict(var_char=dict(max_length=80))))])
        for i, name in enumerate(('Source', 'Target'))]
    edges = [dict(type_name=name, type_id=i, properties=[], vertex_type_pair_relations=[
        dict(source_vertex='Source', destination_vertex=destination, relation='MANY_TO_MANY')])
        for i, (name, destination) in enumerate((('Link', 'Target'), ('ParentSource', 'Source'),
                                                ('ParentTarget', 'Target')))]
    return dict(schema=dict(vertex_types=vertices, edge_types=edges))


def statistics():
    return dict(vertex_type_statistics=[dict(type_id=i, type_name=name, count=500)
                for i, name in enumerate(('Source', 'Target'))],
                edge_type_statistics=[], total_vertex_count=1000, total_edge_count=0)


class NativeEndpointPairTests(unittest.TestCase):
    def test_recursive_set_retains_typed_endpoints_and_raw_identity(self):
        enumeration, _ = endpoint_fixture(recursive=True)
        before = copy.deepcopy(enumeration)
        native, access, builds, rejected = native_realizations(enumeration, {'Source': 'id', 'Target': 'id'})
        self.assertEqual(enumeration, before)
        self.assertFalse(rejected)
        physical = native['candidates'][0]
        self.assertEqual(physical['enumerated_candidate_id'], 'I-endpoints')
        self.assertEqual(physical['keys'], ['n1', 'n0'])
        self.assertEqual(physical['columns'], [])
        self.assertEqual(physical['storage']['kind'], 'derived_edge')
        self.assertTrue(physical['storage']['unique_key'])
        self.assertIn('RETURN DISTINCT n1 AS key_0, `n0` AS key_1', physical['source_query'])
        self.assertEqual(len(builds[physical['id']]['branches']), 2)
        self.assertTrue(all(branch['endpoint_encoding'] == 'primary_keys' and
                            branch['typed_partition']['preserves_graph_identity_through_projections']
                            for branch in builds[physical['id']]['branches']))
        self.assertEqual(access[physical['id']]['value_properties'], [])
        self.assertIsNone(access[physical['id']]['presence_property'])
        self.assertEqual(native['uses'][0]['reads'][0]['columns'], {})
        self.assertEqual(native['uses'][0]['reads'][0]['physical_keys'], ['n1', 'n0'])

    def test_fixed_source_restores_bag_instead_of_trusting_old_distinct(self):
        enumeration, query = endpoint_fixture()
        native, access, builds, rejected = native_realizations(enumeration, {'Source': 'id', 'Target': 'id'})
        self.assertFalse(rejected)
        physical = native['candidates'][0]
        self.assertEqual(physical['kind'], 0)
        self.assertFalse(physical['storage']['unique_key'])
        self.assertNotIn('DISTINCT', physical['source_query'])
        self.assertNotIn('DISTINCT', builds[physical['id']]['branches'][0]['fill'])
        rendered = render_query(query, native['uses'], access, {physical['id']: physical}, stage_count=1)
        self.assertEqual(rendered['status'], 'rewritten', rendered)
        self.assertNotIn(':`Link`', rendered['cypher'])
        self.assertIn('IVF_endpoints-native_Source_Target', rendered['cypher'])

    def test_same_destination_scalar_properties_stay_on_the_retained_node(self):
        enumeration, query = endpoint_fixture(scalar=True)
        native, access, _, rejected = native_realizations(enumeration, {'Source': 'id', 'Target': 'id'})
        self.assertFalse(rejected)
        physical = native['candidates'][0]
        self.assertEqual(physical['keys'], ['n1', 'n0'])
        self.assertEqual(physical['columns'], [])
        self.assertEqual(physical['native_physical_realization']['retained_identity']['properties'], ['id', 'name'])
        rendered = render_query(query, native['uses'], access, {physical['id']: physical}, stage_count=1)
        self.assertEqual(rendered['status'], 'rewritten', rendered)
        actual = signature(rendered['cypher'])
        for property_name in ('id', 'name'):
            expected = signature('t.' + property_name)
            self.assertTrue(any(actual[i:i + len(expected)] == expected
                                for i in range(len(actual))))

    def test_two_destinations_keep_the_unmaterialized_association_online(self):
        enumeration, query = partial_fixture()
        before = copy.deepcopy(enumeration)
        native, access, _, rejected = native_realizations(enumeration, {label: 'id' for label in ('Comment', 'Post', 'Forum')})
        self.assertEqual(enumeration, before)
        self.assertFalse(rejected)
        physical = native['candidates'][0]
        self.assertEqual(physical['keys'], ['n2', 'n1'])
        self.assertEqual(physical['columns'], [])
        self.assertNotIn('Contains', physical['source_query'])
        self.assertNotIn('DISTINCT', physical['source_query'])
        use = native['uses'][0]
        self.assertNotIn('native_lowering_error', use)
        self.assertEqual(use['reads'][0]['covered_relationships'], [0])
        self.assertEqual(use['remaining_relationships'], [1])
        rendered = render_query(query, [use], access, {physical['id']: physical}, stage_count=1)
        self.assertEqual(rendered['status'], 'rewritten', rendered)
        self.assertIn(':`Contains`', rendered['cypher'])
        self.assertNotIn(':`Replies`', rendered['cypher'])

    def test_partial_representation_does_not_discard_edge_identity_overlap(self):
        enumeration, _ = partial_fixture()
        candidate = enumeration['candidates'][0]
        candidate['source_query'] = candidate['source_query'].replace(':Contains', ':Replies')
        physical, transform = physical_realization(candidate)
        self.assertIsNone(transform)
        self.assertEqual(physical, candidate)

    def test_pair_projection_preserves_key_order_and_keeps_property_branch_online(self):
        for chain in (False, True):
            for reverse in (False, True):
                with self.subTest(chain=chain, reverse=reverse):
                    enumeration, query = pair_projection_fixture(chain=chain, reverse=reverse)
                    before = copy.deepcopy(enumeration)
                    native, accesses, _, rejected = native_realizations(enumeration, PAIR_PRIMARY_KEYS)
                    self.assertEqual(enumeration, before)
                    self.assertFalse(rejected)
                    candidate, use = native['candidates'][0], native['uses'][0]
                    self.assertEqual(candidate['keys'], before['candidates'][0]['keys'])
                    self.assertEqual(candidate['columns'], [])
                    self.assertFalse(candidate['storage']['unique_key'])
                    self.assertNotIn('PartOf', candidate['source_query'])
                    self.assertNotIn('DISTINCT', candidate['source_query'])
                    self.assertEqual(use['reads'][0]['covered_relationships'], [2 if chain else 1])
                    self.assertEqual(use['remaining_relationships'], [0, 1] if chain else [0])
                    self.assertEqual(len(use['remaining_pattern']), 2 if chain else 1)
                    self.assertNotIn('native_lowering_error', use)
                    use = dict(use, query_part=native['query_parts']['q/0/0'])
                    rendered = render_query(query, [use], accesses, {candidate['id']: candidate})
                    self.assertEqual(rendered['status'], 'rewritten', rendered)
                    self.assertIn(':`PartOf`', rendered['cypher'])
                    self.assertIn('n0.name', rendered['cypher'])
                    self.assertNotIn(':`Creator`' if chain else ':`Located`', rendered['cypher'])

    def test_recursive_pair_projection_retains_zero_hop_and_bounded_source(self):
        for bounds in ((0, 2**32 - 1), (2, 4)):
            for reverse in (False, True):
                with self.subTest(bounds=bounds, reverse=reverse):
                    enumeration, query = pair_projection_fixture(recursive=True, reverse=reverse, bounds=bounds)
                    if bounds[1] == 2**32 - 1:
                        # The enumerator uses a uint64 sentinel while source
                        # syntax and the compiler's path bound use *0.. .
                        enumeration['query_parts']['q/0/0']['relationships'][1]['upper_bound'] = 2**64 - 1
                    native, accesses, builds, rejected = native_realizations(enumeration, PAIR_PRIMARY_KEYS)
                    self.assertFalse(rejected)
                    candidate, use = native['candidates'][0], native['uses'][0]
                    self.assertTrue(candidate['storage']['unique_key'])
                    self.assertIn('RETURN DISTINCT', candidate['source_query'])
                    self.assertIn('*0..' if bounds[0] == 0 else '*2..4', candidate['source_query'])
                    self.assertEqual(len(builds[candidate['id']]['branches']), 2)
                    self.assertEqual(use['remaining_relationships'], [0])
                    self.assertNotIn('native_lowering_error', use)
                    use = dict(use, query_part=native['query_parts']['q/0/0'])
                    rendered = render_query(query, [use], accesses, {candidate['id']: candidate})
                    self.assertEqual(rendered['status'], 'rewritten', rendered)
                    self.assertIn(':`Creator`', rendered['cypher'])
                    self.assertNotIn(':`ReplyComment`', rendered['cypher'])
                    self.assertIn('COUNT(DISTINCT n1)', rendered['cypher'])

    def test_recursive_pair_projection_rejects_path_counts_and_bound_mismatch(self):
        for change in ('path-count', 'bounds', 'path-output', 'path-semantics'):
            with self.subTest(change=change):
                enumeration, query = pair_projection_fixture(recursive=True)
                part = enumeration['query_parts']['q/0/0']
                if change == 'path-count':
                    part['aggregates'][0]['cypher'] = 'COUNT(n1)'
                elif change == 'bounds':
                    part['relationships'][1]['lower_bound'] = 1
                elif change == 'path-semantics':
                    part['relationships'][1]['path_semantics'] = 'SHORTEST'
                else:
                    part['outputs'].append(dict(kind=1, binding='e1', children=[], type='RECURSIVE_REL'))
                native, accesses, _, rejected = native_realizations(enumeration, PAIR_PRIMARY_KEYS)
                self.assertFalse(rejected)
                self.assertIn('native_lowering_error', native['uses'][0])
                rendered = render_query(query, native['uses'], accesses,
                                        {c['id']: c for c in native['candidates']})
                self.assertEqual(rendered['status'], 'unsupported')

    def test_pair_projection_rejects_optional_identity_overlap_and_wrong_source(self):
        for change in ('optional', 'overlap', 'missing-edge', 'missing-part', 'edge-output'):
            with self.subTest(change=change):
                enumeration, _ = pair_projection_fixture()
                part, use = enumeration['query_parts']['q/0/0'], enumeration['uses'][0]
                if change == 'optional':
                    use['reads'][0]['optional'] = True
                elif change == 'overlap':
                    extra = copy.deepcopy(part['relationships'][1])
                    extra['binding'] = 'extra'
                    part['relationships'].append(extra)
                    part['clauses'][0]['relationships'].append(2)
                elif change == 'missing-edge':
                    use['reads'][0]['covered_relationships'] = [1]
                elif change == 'missing-part':
                    enumeration['query_parts'] = {}
                else:
                    use['outputs'].append(dict(kind=1, binding='e1', children=[], type='REL'))
                native, _, _, rejected = native_realizations(enumeration, PAIR_PRIMARY_KEYS)
                self.assertFalse(rejected)
                self.assertIn('native_lowering_error', native['uses'][0])

    def test_pair_projection_does_not_lower_unrelated_or_filtered_definitions(self):
        for change in ('filtered', 'distinct', 'overlap', 'wrong-value', 'wrong-key', 'recursive-tail'):
            with self.subTest(change=change):
                enumeration, _ = pair_projection_fixture()
                candidate = enumeration['candidates'][0]
                if change == 'filtered':
                    candidate['source_query'] = candidate['source_query'].replace(' RETURN ', ' WHERE n0.name IS NOT NULL RETURN ')
                elif change == 'distinct':
                    candidate['source_query'] = candidate['source_query'].replace(' RETURN ', ' RETURN DISTINCT ')
                elif change == 'overlap':
                    candidate['source_query'] = candidate['source_query'].replace(':PartOf', ':Located')
                elif change == 'wrong-value':
                    candidate['source_query'] = candidate['source_query'].replace('n0.name AS value_0', 'n2.name AS value_0')
                elif change == 'wrong-key':
                    candidate['source_query'] = candidate['source_query'].replace('n1 AS key_0', 'n0 AS key_0')
                else:
                    candidate['source_query'] = candidate['source_query'].replace(':PartOf]', ':PartOf*0..]')
                physical, proof = physical_realization(candidate)
                self.assertIsNone(proof)
                self.assertEqual(physical, candidate)

    def test_pair_projection_has_its_own_cost_source_and_does_not_cap_bag_rows(self):
        for recursive in (False, True):
            with self.subTest(recursive=recursive):
                enumeration, _ = pair_projection_fixture(recursive=recursive)
                original = enumeration['candidates'][0]
                physical, proof = physical_realization(original)
                self.assertNotEqual(physical['source_query'], original['source_query'])
                self.assertIn(proof['kind'], physical['physical_definition_key'])
                self.assertEqual(physical_realization(original, {}), (physical, proof))
                self.assertEqual(proof['source_cardinality'], 'requires_physical_source_estimate')
                if not recursive:
                    size = estimate_storage(physical, {'rows': 1200}, Statistics(statistics()))
                    self.assertEqual(size['estimated_materialized_rows'], 1200)
                    self.assertFalse(size['group_domain_cap_applied'])

    def test_pricing_and_rendering_choose_identical_physical_sources(self):
        for recursive, scalar in ((False, False), (True, False), (False, True)):
            with self.subTest(recursive=recursive, scalar=scalar):
                enumeration, _ = endpoint_fixture(recursive, scalar)
                original = enumeration['candidates'][0]
                without, _ = physical_realization(original)
                with_primary, _ = physical_realization(original, {'Source': 'id', 'Target': 'id'})
                self.assertEqual(without, with_primary)

    def test_wrong_primary_key_does_not_create_a_fictitious_access(self):
        enumeration, _ = endpoint_fixture(recursive=True)
        native, accesses, builds, rejected = native_realizations(enumeration, {'Source': 'id', 'Target': 'wrong'})
        self.assertEqual(len(native['candidates']), 1)
        self.assertIn('I-endpoints-native', rejected)
        self.assertFalse(accesses)
        self.assertFalse(builds)

    def test_direct_script_import_uses_the_same_physical_transform(self):
        enumeration, _ = endpoint_fixture(recursive=True)
        original = enumeration['candidates'][0]
        primary = {'Source': 'id', 'Target': 'id'}
        with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[2] / 'myscripts'), *sys.path]):
            direct = importlib.import_module('index_native_materialization')
            self.assertEqual(direct.physical_realization(original, primary),
                             physical_realization(original, primary))

    def test_failed_usage_lowering_remains_visible_and_cannot_render(self):
        enumeration, query = endpoint_fixture()
        enumeration['uses'][0]['reads'][0]['bindings'].pop('t')
        native, access, _, _ = native_realizations(enumeration, {'Source': 'id', 'Target': 'id'})
        self.assertEqual(len(native['uses']), 1)
        self.assertIn('native_lowering_error', native['uses'][0])
        rendered = render_query(query, native['uses'], access,
                                {c['id']: c for c in native['candidates']}, stage_count=1)
        self.assertEqual(rendered['status'], 'unsupported')

    def test_bag_cardinality_is_not_capped_by_the_old_single_vertex_domain(self):
        enumeration, _ = endpoint_fixture()
        physical, _ = physical_realization(enumeration['candidates'][0])
        size = estimate_storage(physical, {'rows': 1200}, Statistics(statistics()))
        self.assertEqual(size['estimated_materialized_rows'], 1200)
        self.assertFalse(size['group_domain_cap_applied'])
        self.assertEqual(size['row_width_assumptions']['dense_presence_bytes'], 0)
        self.assertEqual(size['row_width_assumptions']['value_bytes'], 0)

    def test_hypothetical_catalog_rejects_stale_raw_source_row_estimates(self):
        enumeration, _ = endpoint_fixture()
        stale = {'I-endpoints': {'estimated_materialized_rows': 20}}
        result = hypothetical_native_catalog(enumeration, declared_schema(), statistics(), stale)
        self.assertIn('I-endpoints-native', result['failures'])
        self.assertFalse(result['accesses'])
        physical, _ = physical_realization(enumeration['candidates'][0])
        fresh = {'I-endpoints': dict(estimated_materialized_rows=1200,
            physical_source_query=physical['source_query'], physical_definition_key=physical['physical_definition_key'])}
        result = hypothetical_native_catalog(enumeration, declared_schema(), statistics(), fresh)
        self.assertFalse(result['failures'])
        self.assertEqual(sum(row['count'] for row in result['evidence']['derived_cardinalities'].values()), 1200)

    def test_budget_plans_the_new_physical_source_before_pricing(self):
        enumeration, _ = endpoint_fixture()
        physical, _ = physical_realization(enumeration['candidates'][0])
        source_statistics = statistics()
        # The native endpoint bag needs a source-edge bound, independent of the
        # planner point cardinality. Missing table statistics must stay unknown.
        source_statistics['edge_type_statistics'] = [dict(type_id=0, type_name='Link',
            vertex_type_pair_statistics=[dict(source_vertex='Source',
                destination_vertex='Target', count=1000)])]
        source_statistics['total_edge_count'] = 1000
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'schema.yaml').write_text(yaml.safe_dump(declared_schema()))
            (root / 'statistics.json').write_text(json.dumps(source_statistics))
            plan = dict(complete=True, executes_queries=False, queries=[dict(id='candidate:I-endpoints', ok=True,
                         columns=[dict(type='NODE'), dict(type='NODE')])])
            with patch('selection.budget.run_probe', return_value=plan) as probe, \
                 patch('selection.budget.estimate_plan', return_value={'rows': 1200}):
                sizes = estimate_candidates(enumeration, root / 'schema.yaml', root / 'statistics.json',
                                            root / 'unused-probe', root)
            self.assertEqual(probe.call_args.args[1]['queries'][0]['cypher'], physical['source_query'])
            self.assertEqual(sizes['I-endpoints']['estimated_materialized_rows'], 1200)
            self.assertEqual(sizes['I-endpoints']['storage_budget_rows'], 1000)
            self.assertEqual(sizes['I-endpoints']['physical_definition_key'], physical['physical_definition_key'])


@unittest.skipUnless(PROBE.is_file(), 'build check_index_rewrites first')
class NativeEndpointPairMetadataTests(unittest.TestCase):
    def check_original(self, recursive):
        enumeration, query = endpoint_fixture(recursive=recursive)
        if not recursive:
            query = 'MATCH (s:Source)-[:Link]->(t:Target) RETURN count(*) AS n'
        native, _, builds, rejected = native_realizations(enumeration, {'Source': 'id', 'Target': 'id'})
        self.assertFalse(rejected)
        candidate = native['candidates'][0]
        schema, definition = candidate_catalog(declared_schema(), candidate, builds[candidate['id']])
        with tempfile.TemporaryDirectory(prefix='native-endpoint-metadata-') as folder:
            root = Path(folder)
            (root / 'schema.yaml').write_text(yaml.safe_dump(schema, sort_keys=False))
            (root / 'input.json').write_text(json.dumps(dict(candidates=[definition], queries=[dict(id='q', cypher=query)])))
            environment = {k: v for k, v in os.environ.items() if k not in
                           ('NEUG_DISABLE_INDEX_REWRITE', 'NEUG_INDEX_REWRITE_ALLOW_TARGETS')}
            process = subprocess.run([str(PROBE), '--compile-only', '--schema', str(root / 'schema.yaml'),
                '--input', str(root / 'input.json'), '--output', str(root / 'output.json')],
                env=environment, capture_output=True, text=True, timeout=60)
            self.assertEqual(process.returncode, 0, process.stderr)
            report = json.loads((root / 'output.json').read_text())
            self.assertFalse(report['opens_database'])
            self.assertFalse(report['executes_queries'])
            self.assertFalse(report['executes_fills'])
            self.assertTrue(report['candidates'][0]['registered'], report)
            self.assertTrue(report['queries'][0]['automatic_rewrite_success'], report['queries'][0])
            self.assertEqual(report['queries'][0]['columns'], report['queries'][0]['baseline_columns'])

    def test_recursive_endpoint_set_is_discovered_from_original_distinct_query(self):
        self.check_original(True)

    def test_fixed_bag_preserves_count_query_without_functional_catalog_claim(self):
        self.check_original(False)
