"""Complete native DISTINCT values retain identity and declared partitions."""
import copy
import unittest

from myscripts.index_native_full_distinct_count import TRANSFORM
from myscripts.index_native_materialization import native_realizations, physical_realization
from myscripts.index_native_storage_model import maintenance_layout, storage_bytes
from myscripts.estimate_bi_index_costs import Statistics
from myscripts.rewrite_index_query import render_query
from selection.budget import admit
from selection.select import digest
from tests.unittest.test_native_distinct_identity import fixture as leaf_fixture
from tests.unittest.test_native_recursive_path_cut import fixture as path_fixture


def leaf_constraints():
    return dict(relationships=[dict(types=['HASCREATOR'], at_most_one_outgoing=True)])


def path_constraints():
    return dict(relationships=[dict(types=['CONTAINS'], at_most_one_incoming=True),
                               dict(types=['CREATOR'], at_most_one_outgoing=True)],
        recursive_paths=[dict(source_labels=['Message'], destination_labels=['Post'],
            relationship_types=['REPLIES'], lower_bound=0, upper_bound=5,
            path_semantics='WALK', finite_matches=True, unique_destination=True)])


class NativeFullDistinctCountTests(unittest.TestCase):
    def assert_full(self, candidate, constraints):
        before = copy.deepcopy(candidate)
        physical, proof = physical_realization(candidate, constraints=constraints)
        self.assertEqual(candidate, before)
        self.assertEqual(proof['kind'], TRANSFORM)
        for field in ('keys', 'columns', 'nodes', 'logical_definition_key'):
            self.assertEqual(physical[field], before[field], field)
        # Fixed-edge partition proofs carry their declarations in the FILL
        # source (consumed by the engine's DISTINCT partition split); the
        # query text is otherwise unchanged. Recursive proofs stay verbatim.
        source = physical['source_query']
        self.assertEqual(source, proof['physical_source_query'])
        original = before['source_query'].strip().rstrip(';')
        if any(step['recursive'] for step in proof['functional_dependency_steps']):
            self.assertEqual(source, original)
            self.assertNotIn('declared_relationship_contract', proof)
        else:
            marker = '/*+ NEUG_ASSUME_FUNCTIONAL_V1 '
            self.assertIn(marker, source)
            head, rest = source.split(marker, 1)
            self.assertEqual(head + rest.split(' */', 1)[1].lstrip('\n'), original)
            declared = proof['declared_relationship_contract']
            self.assertEqual(sorted(r['binding'] for r in declared['relationships']),
                             sorted({s['relationship_binding'] for s in proof['functional_dependency_steps']}))
        self.assertNotEqual(physical['definition_key'], before['definition_key'])
        self.assertEqual(proof['source_cardinality'], 'requires_physical_source_estimate')
        self.assertFalse(proof['uses_scalar_primary_key_for_counted_identity'])
        self.assertTrue(proof['preserves_logical_recoveries'])
        self.assertEqual(maintenance_layout(physical)['internal_columns'],
                         [dict(type='INT64', role='group_row_count')])
        self.assertEqual(maintenance_layout(physical)['maintenance_strategy'], 'source_query_recompute')
        return physical, proof

    def test_leaf_relationship_identity_determines_its_single_owner(self):
        candidate = leaf_fixture()[0]['candidates'][0]
        physical, proof = self.assert_full(candidate, leaf_constraints())
        self.assertEqual(physical['storage']['kind'], 'vertex')
        self.assertEqual(proof['initially_known_node_bindings'], ['n0', 'n1'])
        self.assertEqual(proof['functional_dependency_steps'][0]['rule'], 'at_most_one_outgoing')
        self.assertIn('COUNT(DISTINCT `e0`)', physical['source_query'])

    def test_recursive_count_uses_exact_finite_endpoint_contract(self):
        candidate = path_fixture()[0]
        _, proof = self.assert_full(candidate, path_constraints())
        self.assertEqual(proof['counted_identity']['kind'], 'typed_node_identity')
        self.assertEqual({step['rule'] for step in proof['functional_dependency_steps']},
                         {'unique_destination', 'at_most_one_incoming', 'at_most_one_outgoing'})

    def test_recursive_contract_defaults_to_walk(self):
        candidate = path_fixture()[0]
        constraints = path_constraints()
        del constraints['recursive_paths'][0]['path_semantics']
        self.assert_full(candidate, constraints)
        constraints['recursive_paths'][0]['path_semantics'] = 'TRAIL'
        _, proof = physical_realization(candidate, constraints=constraints)
        self.assertNotEqual(proof and proof['kind'], TRANSFORM)

    def test_no_declarations_or_wrong_fixed_direction_retains_existing_residual(self):
        candidate = leaf_fixture()[0]['candidates'][0]
        expected, _ = physical_realization(candidate)
        for constraints in (None, {}, {'relationships': []},
                {'relationships': [dict(types=['HASCREATOR'], unique_endpoints=True)]},
                {'relationships': [dict(types=['HASCREATOR'], at_most_one_incoming=True)]},
                {'relationships': [dict(types=['HASCREATOR'], at_most_one_outgoing=1)]}):
            with self.subTest(constraints=constraints):
                actual, proof = physical_realization(candidate, constraints=constraints)
                self.assertEqual(actual, expected)
                self.assertEqual(proof['kind'], 'distinct_relationship_leaf_residual_v1')

    def test_source_aliases_are_preserved_but_mismatched_binding_identity_is_not_inferred(self):
        candidate = leaf_fixture()[0]['candidates'][0]
        candidate['source_query'] = candidate['source_query'].replace('AS key_0', 'AS owner_key')
        physical, _ = self.assert_full(candidate, leaf_constraints())
        self.assertIn('AS owner_key', physical['source_query'])
        candidate['source_query'] = candidate['source_query'].replace('COUNT(DISTINCT `e0`)',
            'COUNT(DISTINCT `e1`)')
        physical, proof = physical_realization(candidate, constraints=leaf_constraints())
        self.assertIsNone(proof)
        self.assertEqual(physical, candidate)

    def test_unrecognized_filtered_shape_does_not_gain_a_full_count_proof(self):
        candidate = path_fixture()[0]
        candidate['source_query'] = candidate['source_query'].replace('RETURN', 'WHERE n1.id > 0 RETURN')
        physical, proof = physical_realization(candidate, constraints=path_constraints())
        self.assertIsNone(proof)
        self.assertEqual(physical, candidate)

    def test_one_declaration_must_cover_the_complete_type_union(self):
        candidate = leaf_fixture()[0]['candidates'][0]
        candidate['source_query'] = candidate['source_query'].replace('`e1`:`HASCREATOR`',
            '`e1`:`HASCREATOR_A`|`HASCREATOR_B`')
        for declarations in (
                [dict(types=['HASCREATOR_A'], at_most_one_outgoing=True)],
                [dict(types=[label], at_most_one_outgoing=True)
                 for label in ('HASCREATOR_A', 'HASCREATOR_B')]):
            _, proof = physical_realization(candidate, constraints=dict(relationships=declarations))
            self.assertEqual(proof['kind'], 'distinct_relationship_leaf_residual_v1')
        self.assert_full(candidate, dict(relationships=[dict(
            types=['HASCREATOR_A', 'HASCREATOR_B'], at_most_one_outgoing=True)]))

    def test_recursive_domain_direction_bounds_and_finiteness_are_not_guessed(self):
        candidate = path_fixture()[0]
        changes = (
            lambda c: c['recursive_paths'][0].update(unique_destination=False),
            lambda c: c['recursive_paths'][0].update(unique_source=True, unique_destination=False),
            lambda c: c['recursive_paths'][0].update(finite_matches=False),
            lambda c: c['recursive_paths'][0].update(finite_matches=1),
            lambda c: c['recursive_paths'][0].update(source_labels=['AnotherMessage']),
            lambda c: c['recursive_paths'][0].update(destination_labels=['AnotherPost']),
            lambda c: c['recursive_paths'][0].update(relationship_types=['OTHER']),
            lambda c: c['recursive_paths'][0].update(lower_bound=1),
            lambda c: c['recursive_paths'][0].update(upper_bound=6),
            lambda c: c['recursive_paths'][0].update(path_semantics='TRAIL'),
            lambda c: c['relationships'][0].update(at_most_one_incoming=False),
            lambda c: c['relationships'][1].update(at_most_one_outgoing=False),
        )
        expected, _ = physical_realization(candidate)
        for change in changes:
            constraints = path_constraints()
            change(constraints)
            actual, proof = physical_realization(candidate, constraints=constraints)
            self.assertEqual(actual, expected)
            self.assertEqual(proof['kind'], 'distinct_node_recursive_path_cut_v1')

    def test_unbounded_spelling_matches_uint64_contract_not_finite_uint32_bound(self):
        candidate = path_fixture()[0]
        candidate['source_query'] = candidate['source_query'].replace('*0..5', '*0..')
        constraints = path_constraints()
        constraints['recursive_paths'][0]['upper_bound'] = 2**64 - 1
        self.assert_full(candidate, constraints)
        constraints['recursive_paths'][0]['upper_bound'] = 2**32 - 1
        _, proof = physical_realization(candidate, constraints=constraints)
        self.assertEqual(proof['kind'], 'distinct_node_recursive_path_cut_v1')

    def test_reverse_recursive_endpoint_requires_unique_source(self):
        candidate = path_fixture()[0]
        candidate['columns'][0]['expression'].update(binding='n1', cypher='`n1`', type='NODE(LABELS(Post,))')
        candidate['source_query'] = candidate['source_query'].replace('COUNT(DISTINCT `n2`)', 'COUNT(DISTINCT `n1`)')
        constraints = path_constraints()
        _, proof = physical_realization(candidate, constraints=constraints)
        self.assertEqual(proof['kind'], 'distinct_node_recursive_path_cut_v1')
        constraints['recursive_paths'][0].update(unique_source=True, unique_destination=False)
        _, proof = self.assert_full(candidate, constraints)
        self.assertIn('unique_source', [step['rule'] for step in proof['functional_dependency_steps']])

    def test_parallel_witnesses_do_not_enable_count_star_normalization(self):
        candidate = path_fixture()[0]
        constraints = path_constraints()
        constraints['recursive_paths'][0]['unique_path'] = False
        physical, _ = self.assert_full(candidate, constraints)
        self.assertIn('COUNT(DISTINCT `n2`)', physical['source_query'])
        witnesses = [('Forum', ('Message', 7), 'Person', path) for path in ('path-a', 'path-b')]
        distinct = {message for _, message, _, _ in witnesses}
        self.assertEqual(len(distinct), 1)
        self.assertNotEqual(len(distinct), len(witnesses))

    def test_overlapping_scalar_ids_in_typed_domains_remain_separate_objects(self):
        candidate = path_fixture()[0]
        candidate['nodes'][2]['labels'] = ['Message', 'AnotherMessage']
        candidate['source_query'] = candidate['source_query'].replace('`n2`:`Message`',
            '`n2`:`Message`:`AnotherMessage`')
        candidate['columns'][0]['expression']['type'] = 'NODE(LABELS(Message,AnotherMessage,))'
        constraints = path_constraints()
        constraints['recursive_paths'][0]['source_labels'] = ['Message', 'AnotherMessage']
        physical, proof = self.assert_full(candidate, constraints)
        self.assertEqual(proof['counted_identity']['labels'], ['Message', 'AnotherMessage'])
        self.assertIn('COUNT(DISTINCT `n2`)', physical['source_query'])
        objects = [('Message', 7), ('AnotherMessage', 7), ('Message', 7)]
        self.assertEqual(len(set(objects)), 2)
        self.assertNotEqual(len(set(objects)), len({scalar for _, scalar in objects}))
        constraints['recursive_paths'][0]['source_labels'].pop()
        _, proof = physical_realization(candidate, constraints=constraints)
        self.assertEqual(proof['kind'], 'distinct_node_recursive_path_cut_v1')

    def test_native_uses_keep_partition_recovery_and_read_complete_scalar(self):
        enumeration, _ = leaf_fixture()
        enumeration['input']['constraints'] = leaf_constraints()
        original = copy.deepcopy(enumeration['uses'][0])
        native, accesses, builds, rejected = native_realizations(enumeration,
            dict(Person='id', Message='id', Reader='id'))
        self.assertFalse(rejected, rejected)
        candidate, use = native['candidates'][0], native['uses'][0]
        self.assertEqual(use['recoveries'], original['recoveries'])
        self.assertEqual(use['reads'], original['reads'])
        self.assertEqual(use['remaining_relationships'], original['remaining_relationships'])
        self.assertEqual(candidate['native_physical_realization']['kind'], TRANSFORM)
        self.assertIn('COUNT(DISTINCT `e0`)', builds[candidate['id']]['branches'][0]['fill'])
        self.assertTrue(accesses[candidate['id']]['presence_count_property'])
        rendered = render_query(enumeration['input']['queries'][0]['cypher'], [use], accesses,
            {candidate['id']: candidate})
        self.assertEqual(rendered['status'], 'rewritten', rendered)
        self.assertNotIn('LIKES', rendered['cypher'])
        self.assertNotIn('HASCREATOR', rendered['cypher'])
        self.assertIn('sum(', rendered['cypher'].lower())

    def test_changed_native_representation_rejects_archived_residual_prices(self):
        enumeration, _ = leaf_fixture()
        original = enumeration['candidates'][0]
        residual, _ = physical_realization(original)
        enumeration['input']['constraints'] = leaf_constraints()
        full, _ = physical_realization(original, constraints=leaf_constraints())
        estimate = dict(source_query_sha256=digest(original['source_query']),
            definition_key=original['definition_key'], status='estimated', estimated_bytes=1,
            physical_source_query=residual['source_query'],
            physical_definition_key=residual['physical_definition_key'])
        with self.assertRaisesRegex(ValueError, 'predates the native physical'):
            admit(enumeration, {original['id']: estimate}, 100)
        estimate.update(physical_source_query=full['source_query'],
                        physical_definition_key=full['physical_definition_key'])
        admitted, _ = admit(enumeration, {original['id']: estimate}, 100)
        self.assertEqual(len(admitted['candidates']), 1)

    def test_private_full_distinct_state_is_charged_on_actual_dense_carrier(self):
        original = leaf_fixture()[0]['candidates'][0]
        full, _ = self.assert_full(original, leaf_constraints())
        stats = Statistics(dict(vertex_type_statistics=[dict(type_name='Person', count=100)],
                                edge_type_statistics=[]))
        public = storage_bytes('vertex', [['Person']], full['columns'], 100, stats)
        private = storage_bytes('vertex', [['Person']], full['columns'], 100, stats,
                                internal_columns=maintenance_layout(full)['internal_columns'])
        self.assertEqual(private['estimated_bytes'] - public['estimated_bytes'],
                         private['components'][0]['internal_columns_bytes'])
        self.assertGreater(private['components'][0]['internal_columns_bytes'], 0)


if __name__ == '__main__':
    unittest.main()
