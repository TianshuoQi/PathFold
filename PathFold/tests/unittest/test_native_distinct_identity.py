"""A DISTINCT leaf edge remains a real edge; no database is opened here."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
import yaml

from myscripts.index_native_distinct_identity import (
    TRANSFORM, distinct_identity_realization, permits_partial_optional_identity_read,
    rewrite_distinct_identity_use)
from myscripts.index_native_materialization import native_realizations
from myscripts.rewrite_index_query import render_query
from tests.unittest import test_production_rewrite_probe as probe_tests


def fixture():
    operand = dict(kind=1, binding='e0', children=[], cypher='`e0`',
                   type='REL(LABELS(LIKES,))', nullable=True)
    candidate = dict(id='I-leaf', definition_key='logical-leaf-count',
        logical_definition_key='logical-leaf-count', kind=1, keys=['n2'],
        nodes=[dict(binding=name, labels=[label]) for name, label in
               [('n0', 'Reader'), ('n1', 'Message'), ('n2', 'Person')]],
        predicates=[], columns=[dict(kind=8, type='INT64', expression=operand,
                                    structural_key='count-distinct-like')],
        storage=dict(kind='vertex', unique_key=True, structural_key='vertex',
                     preserves_null=True, preserves_group_presence=True),
        source_query='MATCH (`n0`:`Reader`)-[`e0`:`LIKES`]->(`n1`:`Message`), '
                     '(`n1`:`Message`)-[`e1`:`HASCREATOR`]->(`n2`:`Person`) '
                     'RETURN `n2` AS key_0, COUNT(DISTINCT `e0`) AS value_0',
        validation=dict(semantic_proof='rule_checked_under_declared_contracts',
                        source_binding='passed'))
    counted = dict(operand, binding='_like', cypher='`_like`')
    aggregate = dict(kind=5, binding='', name='COUNT', type='INT64',
                     children=[counted], cypher='COUNT(DISTINCT `_like`)', distinct=True)
    group = dict(kind=2, binding='_root', name='id', type='INT64', children=[],
                 cypher='`_root`.`id`')
    nodes = [dict(binding=name, labels=[label]) for name, label in
             [('_root', 'Person'), ('_owner', 'Person'),
              ('_message', 'Message'), ('_reader', 'Reader')]]
    relationships = [dict(binding=name, source=source, destination=destination,
        types=[label], directed=True, recursive=False) for name, source, destination, label in
        [('_visits', 0, 1, 'VISITS'), ('_creator', 2, 1, 'HASCREATOR'), ('_like', 3, 2, 'LIKES')]]
    part = dict(nodes=nodes, relationships=relationships, aggregates=[aggregate],
        input_bindings=[], clauses=[
            dict(position=0, optional=False, nodes=[0, 1], relationships=[0], predicates=[]),
            dict(position=1, optional=True, nodes=[1, 2, 3], relationships=[1, 2], predicates=[],
                 bound_before=['_root', '_owner'])])
    use = dict(source='q/0/0', scope='local', candidate_ids=[candidate['id']],
        definitions=[candidate['definition_key']], aliases=dict(_root='root', _owner='owner',
            _message='message', _reader='reader', _like='like'), distinct=False,
        group_by=[group], outputs=[group, aggregate], remaining_relationships=[0],
        remaining_pattern=['(`_root`)-[`_visits`:VISITS]->(`_owner`)'], remaining_filters=[],
        singleton_empty_input=True, query_part=part,
        reads=[dict(bindings=dict(_owner='n2', _message='n1', _reader='n0', _like='e0', _creator='e1'),
            columns={'count-distinct-like': 0}, carriers=[7], covered_relationships=[1, 2],
            optional=True, clause=1, match_predicates=[], no_match_projections={})],
        recoveries=[dict(rule='R2partition', reads=[0], aggregate=aggregate,
            required_columns=['count-distinct-like'], deduplicate_bindings=['_root', '_owner'],
            no_match_operand=dict(kind=0, cypher='NULL', nullable=True))])
    query = ('MATCH (root:Person)-[:VISITS]->(owner:Person) '
             'OPTIONAL MATCH (owner)<-[:HASCREATOR]-(message:Message)<-[like:LIKES]-(reader:Reader) '
             'RETURN root.id AS id, COUNT(DISTINCT like) AS score ORDER BY score DESC, id')
    enumeration = dict(candidates=[candidate], uses=[use], query_parts={'q/0/0': part},
                       input=dict(queries=[dict(id='q', cypher=query)]))
    vertices = [dict(type_id=i, type_name=label, primary_keys=['id'], properties=[dict(
        property_id=0, property_name='id', property_type=dict(primitive_type='DT_SIGNED_INT64'))])
        for i, label in enumerate(('Person', 'Message', 'Reader'))]
    edges = [dict(type_id=i, type_name=label, properties=[], vertex_type_pair_relations=[dict(
        source_vertex=source, destination_vertex=destination, relation='MANY_TO_MANY')])
        for i, (label, source, destination) in enumerate([
            ('VISITS', 'Person', 'Person'), ('HASCREATOR', 'Message', 'Person'),
            ('LIKES', 'Reader', 'Message')])]
    return enumeration, dict(schema=dict(vertex_types=vertices, edge_types=edges))


class NativeDistinctIdentityTests(unittest.TestCase):
    def test_source_is_a_bag_and_logical_count_definition_is_preserved(self):
        original = fixture()[0]['candidates'][0]
        before = copy.deepcopy(original)
        physical, proof = distinct_identity_realization(original)
        self.assertEqual(original, before)
        self.assertEqual(physical['id'], original['id'])
        self.assertEqual(physical['logical_definition_key'], original['logical_definition_key'])
        self.assertNotEqual(physical['definition_key'], original['definition_key'])
        self.assertEqual(physical['keys'], ['n2', 'n1'])
        self.assertEqual(physical['columns'], [])
        self.assertFalse(physical['storage']['unique_key'])
        self.assertNotIn('DISTINCT', physical['source_query'])
        self.assertNotIn('LIKES', physical['source_query'])
        self.assertIn('HASCREATOR', physical['source_query'])
        self.assertTrue(proof['cardinality_changed'])
        self.assertEqual(proof['logical_source_query'], original['source_query'])

    def test_every_usage_keeps_the_real_counted_relationship_online(self):
        enumeration, _ = fixture()
        original, use = enumeration['candidates'][0], enumeration['uses'][0]
        physical, proof = distinct_identity_realization(original)
        before = copy.deepcopy(use)
        adapted = rewrite_distinct_identity_use(use, original['id'], proof, enumeration['query_parts'])
        self.assertEqual(use, before)
        self.assertEqual(adapted['remaining_relationships'], [0, 2])
        self.assertEqual(adapted['reads'][0]['covered_relationships'], [1])
        self.assertEqual(adapted['reads'][0]['columns'], {})
        self.assertEqual(adapted['reads'][0]['enumerated_carriers'], [7])
        self.assertEqual(adapted['reads'][0]['physical_key_bindings'], ['_owner', '_message'])
        self.assertEqual(adapted['recoveries'], [])
        self.assertEqual(adapted['outputs'], use['outputs'])
        self.assertTrue(permits_partial_optional_identity_read(physical, adapted['reads'][0], use['query_part']))

    def test_native_renderer_joins_original_like_in_the_same_optional(self):
        enumeration, _ = fixture()
        native, accesses, builds, rejected = native_realizations(
            enumeration, dict(Person='id', Message='id', Reader='id'))
        self.assertFalse(rejected, rejected)
        candidate, use = native['candidates'][0], native['uses'][0]
        self.assertEqual(candidate['native_identity_transform']['kind'], TRANSFORM)
        result = render_query(enumeration['input']['queries'][0]['cypher'], [use], accesses,
                              {candidate['id']: candidate})
        self.assertEqual(result['status'], 'rewritten', result)
        text = result['cypher']
        self.assertIn('COUNT(DISTINCT like)', text)
        self.assertIn('LIKES', text)
        self.assertIn('IVF_', text)
        self.assertNotIn('HASCREATOR', text)
        self.assertNotIn('SUM(', text)
        self.assertEqual(text.count('OPTIONAL MATCH'), 1)
        fills = [command for command in builds[candidate['id']]['commands'] if command.startswith('FILL')]
        self.assertTrue(fills)
        self.assertTrue(all('LIKES' not in fill and 'DISTINCT' not in fill for fill in fills))

    def test_missing_markers_and_modified_boundaries_do_not_enable_partial_optional(self):
        enumeration, _ = fixture()
        physical, proof = distinct_identity_realization(enumeration['candidates'][0])
        use = rewrite_distinct_identity_use(enumeration['uses'][0], 'I-leaf', proof, {})
        for modification in (
                lambda c, r, p: r.pop('native_identity_residual'),
                lambda c, r, p: c['storage'].update(unique_key=True),
                lambda c, r, p: p['relationships'][2].update(types=['OTHER']),
                lambda c, r, p: p['clauses'][1].update(predicates=[dict(cypher='false')]),
                lambda c, r, p: c.update(source_query=c['source_query'] + ' LIMIT 1')):
            candidate, read, part = copy.deepcopy((physical, use['reads'][0], use['query_part']))
            modification(candidate, read, part)
            self.assertFalse(permits_partial_optional_identity_read(candidate, read, part))

    def test_nonleaf_filtered_recursive_and_other_aggregate_shapes_stay_raw(self):
        original = fixture()[0]['candidates'][0]
        for modification in (
                lambda c: c.update(keys=['n1']),
                lambda c: c.update(predicates=[dict(cypher='true')]),
                lambda c: c['columns'][0].update(kind=2),
                lambda c: c['columns'][0]['expression'].update(type='NODE'),
                lambda c: c.update(source_query=c['source_query'].replace('`e1`:`HASCREATOR`', '`e1`:`HASCREATOR`*1..2')),
                lambda c: c.update(source_query=c['source_query'].replace('RETURN', 'WHERE n1.id > 0 RETURN'))):
            candidate = copy.deepcopy(original)
            modification(candidate)
            returned, proof = distinct_identity_realization(candidate)
            self.assertIsNone(proof)
            self.assertEqual(returned, candidate)

    def test_parallel_edges_and_overlapping_owners_preserve_the_distinct_set(self):
        # Two creators own the same message; two physical likes share endpoints.
        # Scalar per-owner counts sum to 4, while the true distinct count is 2.
        creator_rows = [('message', 'a'), ('message', 'a'), ('message', 'b')]
        likes = [('reader', 'message', 'physical-edge-1'), ('reader', 'message', 'physical-edge-2')]
        outer_owners = ['a', 'a', 'b', 'absent']
        original = {edge for owner in outer_owners for message, creator in creator_rows
                    if owner == creator for _, target, edge in likes if target == message}
        materialized = [(owner, message) for message, owner in creator_rows]
        restored = {edge for owner in outer_owners for key, message in materialized
                    if owner == key for _, target, edge in likes if target == message}
        self.assertEqual(restored, original)
        self.assertEqual(len(restored), 2)
        self.assertNotEqual(sum(len({edge for _, target, edge in likes
                                    if any(message == target and creator == owner
                                           for message, creator in creator_rows)})
                                for owner in set(outer_owners)), len(original))


@unittest.skipUnless(probe_tests.PROBE.is_file(), 'build check_index_rewrites first')
class NativeDistinctIdentityProductionTests(unittest.TestCase):
    run_probe = probe_tests.ProductionRewriteProbeTests.run_probe

    def test_automatic_discovery_keeps_distinct_identity_with_many_to_many_creator(self):
        from selection.check_automatic_rewrites import audit
        enumeration, schema = fixture()
        with tempfile.TemporaryDirectory(prefix='pathfold-distinct-identity-metadata-') as folder:
            result = audit(enumeration, schema, Path(folder) / 'audit', probe=probe_tests.PROBE)
            request = json.loads((Path(folder) / 'audit/candidate-000000/input.json').read_text())
            declared_schema = yaml.safe_load(
                (Path(folder) / 'audit/candidate-000000/schema.yaml').read_text())
        self.assertEqual(result['raw_candidate_count'], 1)
        self.assertEqual(result['automatic_witness_count'], 1, result)
        self.assertEqual(request['queries'], enumeration['input']['queries'])
        self.assertFalse(result['executes_ddl'])
        checked = result['candidates'][0]['query_results'][0]
        self.assertEqual(checked['columns'], checked['baseline_columns'])
        self.assertIn('LIKES', checked['logical_plan'])
        self.assertNotIn('HASCREATOR', checked['logical_plan'])
        # The printer uses aggregate aliases, so inspect the surviving typed
        # relationship read rather than searching it for the word DISTINCT.
        self.assertTrue(any(read['kind'] == 'relationship' and read['table'] == 'LIKES'
                            for read in checked['reads']))
        self.assertTrue(any(read['kind'] == 'relationship' and read['table'].startswith('IVF_')
                            for read in checked['introduced_reads']))

        # The source edge really is removed. Its original identity cannot be
        # substituted with the identity of the new physical relationship.
        query = request['queries'][0]['cypher'].replace(
            '[:HASCREATOR]', '[creator:HASCREATOR]').replace(
            'COUNT(DISTINCT like)', 'COUNT(DISTINCT creator)')
        process, negative = self.run_probe(request['candidates'],
            [dict(id='removed-identity', cypher=query)], declared_schema=declared_schema)
        self.assertEqual(process.returncode, 0, process.stderr)
        row = negative['queries'][0]
        self.assertTrue(row['planned'], row)
        self.assertFalse(row['automatic_rewrite_success'], row)


if __name__ == '__main__':
    unittest.main()
