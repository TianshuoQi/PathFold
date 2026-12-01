"""Identity-preserving recursive physical alternatives; no graph execution."""
import copy
import json
from pathlib import Path
import unittest

from myscripts.index_native_recursive_path_cut import (
    TRANSFORM, recursive_path_cut_realization, rewrite_recursive_path_cut_use,
    permits_partial_optional_recursive_path_cut_read)




def fixture(optional=True):
    nodes = [dict(binding='n' + str(i), labels=[label])
             for i, label in enumerate(('Forum', 'Post', 'Message', 'Person'))]
    operand = dict(kind=1, binding='n2', children=[], cypher='`n2`',
                   type='NODE(LABELS(Message,))', nullable=True)
    aggregate = dict(kind=5, binding='', name='COUNT', children=[operand],
                     cypher='COUNT(DISTINCT `n2`)', type='INT64', nullable=True)
    group = dict(kind=2, binding='n3', name='id', children=[], cypher='`n3`.`id`', type='INT64')
    pattern = ('(`n0`:`Forum`)-[`e0`:`CONTAINS`]->(`n1`:`Post`), '
               '(`n2`:`Message`)-[`e1`:`REPLIES`*0..5]->(`n1`:`Post`), '
               '(`n2`:`Message`)-[`e2`:`CREATOR`]->(`n3`:`Person`)')
    candidate = dict(id='I-path', kind=1, definition_key='logical-path-count',
        logical_definition_key='logical-path-count', keys=['n0', 'n3'], nodes=nodes,
        predicates=[], columns=[dict(kind=8, type='INT64', expression=operand, structural_key='counted')],
        storage=dict(kind='derived_edge', unique_key=True, structural_key='logical-pair',
                     preserves_null=True, preserves_group_presence=True),
        source_query='MATCH ' + pattern + '\nRETURN `n0` AS key_0, `n3` AS key_1, '
                     'COUNT(DISTINCT `n2`) AS value_0',
        validation=dict(semantic_proof='rule_checked_under_declared_contracts', source_binding='passed'))
    relationships = [dict(binding='e' + str(i), source=source, destination=destination,
        types=[label], directed=True, recursive=i == 1, lower_bound=0 if i == 1 else 1,
        upper_bound=5 if i == 1 else 1, path_semantics='WALK', match_group=int(optional))
        for i, (source, destination, label) in enumerate(((0, 1, 'CONTAINS'),
                                                       (2, 1, 'REPLIES'), (2, 3, 'CREATOR')))]
    clause = dict(position=int(optional), nodes=[0, 1, 2, 3], relationships=[0, 1, 2],
        optional=optional, predicates=[], bound_before=['n0', 'n3'] if optional else [],
        introduced=['n1', 'n2', 'e0', 'e1', 'e2'] if optional else ['n0', 'n1', 'n2', 'n3', 'e0', 'e1', 'e2'])
    clauses = ([dict(position=0, nodes=[0, 3], relationships=[], optional=False,
                    predicates=[], bound_before=[], introduced=['n0', 'n3'])] if optional else []) + [clause]
    part = dict(nodes=nodes, relationships=relationships, aggregates=[aggregate],
                group_by=[group], outputs=[group, aggregate], predicates=[], input_bindings=[],
                distinct=False, clauses=clauses, unsupported_reason='')
    read = dict(bindings={name: name for name in ('n0', 'n1', 'n2', 'n3', 'e0', 'e1', 'e2')},
        columns={'counted': 0}, carriers=[1], covered_relationships=[0, 1, 2],
        clause=int(optional), optional=optional, match_predicates=[], no_match_projections={})
    use = dict(source='q/0/0', query_part_ref='q/0/0', candidate_ids=['I-path'],
        definitions=['logical-path-count'], scope='local', aliases={}, distinct=False,
        reads=[read], recoveries=[dict(rule='R2partition', reads=[0], aggregate=aggregate)],
        outputs=[group, aggregate], group_by=[group], post_expressions=[],
        remaining_relationships=[], remaining_pattern=[], remaining_filters=[])
    query = ('MATCH (`n0`:`Forum`), (`n3`:`Person`) OPTIONAL ' if optional else '') + (
        'MATCH ' + pattern + ' RETURN `n3`.`id`, COUNT(DISTINCT `n2`) AS total')
    return candidate, use, {'q/0/0': part}, query


class NativeRecursivePathCutTests(unittest.TestCase):
    def test_physical_source_preserves_counted_node_and_exact_recursive_domain(self):
        original, _, _, _ = fixture()
        before = copy.deepcopy(original)
        physical, proof = recursive_path_cut_realization(original)
        self.assertEqual(original, before)
        self.assertEqual(physical['id'], original['id'])
        self.assertEqual(physical['logical_definition_key'], original['logical_definition_key'])
        self.assertEqual(physical['keys'], ['n0', 'n2'])
        self.assertEqual(physical['columns'], [])
        self.assertEqual([n['binding'] for n in physical['nodes']], ['n0', 'n1', 'n2'])
        self.assertTrue(physical['storage']['unique_key'])
        self.assertIn('RETURN DISTINCT `n0` AS key_0, `n2` AS key_1', physical['source_query'])
        self.assertIn('*0..5', physical['source_query'])
        self.assertNotIn('CREATOR', physical['source_query'])
        self.assertNotIn('COUNT(', physical['source_query'])
        self.assertEqual(proof['source_cardinality'], 'requires_physical_source_estimate')

    def test_optional_use_restores_creator_in_the_same_clause_and_keeps_count(self):
        candidate, use, parts, _ = fixture()
        physical, proof = recursive_path_cut_realization(candidate)
        before = copy.deepcopy(use)
        adapted = rewrite_recursive_path_cut_use(use, candidate['id'], proof, parts)
        self.assertEqual(use, before)
        self.assertEqual(adapted['reads'][0]['covered_relationships'], [0, 1])
        self.assertEqual(adapted['remaining_relationships'], [2])
        self.assertEqual(adapted['recoveries'], [])
        self.assertEqual(adapted['outputs'], use['outputs'])
        self.assertEqual(adapted['reads'][0]['physical_key_bindings'], ['n0', 'n2'])
        self.assertTrue(permits_partial_optional_recursive_path_cut_read(
            physical, adapted['reads'][0], parts['q/0/0']))

    def test_reverse_key_order_keeps_a_distinct_ordered_physical_pair(self):
        original, _, _, _ = fixture()
        original['keys'] = ['n3', 'n0']
        original['source_query'] = original['source_query'].replace(
            '`n0` AS key_0, `n3` AS key_1', '`n3` AS key_0, `n0` AS key_1')
        physical, _ = recursive_path_cut_realization(original)
        self.assertEqual(physical['keys'], ['n2', 'n0'])

    def test_unsupported_source_shapes_keep_the_raw_candidate(self):
        original, _, _, _ = fixture()
        for change in (
                lambda c: c['columns'][0].update(kind=2),
                lambda c: c.update(predicates=[{'cypher': 'true'}]),
                lambda c: c.update(source_query=c['source_query'] + ' LIMIT 1'),
                lambda c: c.update(source_query=c['source_query'].replace('`e2`:`CREATOR`', '`e2`:`REPLIES`')),
                lambda c: c.update(source_query=c['source_query'].replace('RETURN', 'WHERE n1.id > 0 RETURN'))):
            modified = copy.deepcopy(original)
            change(modified)
            candidate, proof = recursive_path_cut_realization(modified)
            self.assertIsNone(proof)
            self.assertEqual(candidate, modified)

        disconnected = copy.deepcopy(original)
        disconnected['nodes'].extend(dict(binding='n' + str(i), labels=['Message'])
                                     for i in (4, 5, 6))
        disconnected['source_query'] = disconnected['source_query'].replace(
            '\nRETURN', ', (`n4`:`Message`)-[`e3`:`X`]->(`n5`:`Message`), '
            '(`n5`:`Message`)-[`e4`:`Y`]->(`n6`:`Message`), '
            '(`n6`:`Message`)-[`e5`:`Z`]->(`n4`:`Message`)\nRETURN')
        candidate, proof = recursive_path_cut_realization(disconnected)
        self.assertIsNone(proof)
        self.assertEqual(candidate, disconnected)

    def test_changed_bounds_path_semantics_scope_and_nullable_boundary_are_rejected(self):
        candidate, use, parts, _ = fixture()
        _, proof = recursive_path_cut_realization(candidate)
        for change in (
                lambda u, p: p['relationships'][1].update(lower_bound=1),
                lambda u, p: p['relationships'][1].update(upper_bound=6),
                lambda u, p: p['relationships'][1].update(path_semantics='TRAIL'),
                lambda u, p: p['clauses'][1]['bound_before'].append('n2'),
                lambda u, p: p['input_bindings'].append('n1'),
                lambda u, p: p['clauses'][1].update(predicates=[dict(kind=0, cypher='false', children=[])]),
                lambda u, p: p['clauses'][1].update(relationships=[0, 1]),
                lambda u, p: p['aggregates'][0].update(cypher='COUNT(`n2`)')):
            altered, data = copy.deepcopy((use, parts))
            change(altered, data['q/0/0'])
            with self.assertRaises(ValueError):
                rewrite_recursive_path_cut_use(altered, candidate['id'], proof, data)

    def test_hidden_property_and_volatile_predicate_cannot_cross_the_cut(self):
        candidate, use, parts, _ = fixture(optional=False)
        _, proof = recursive_path_cut_realization(candidate)
        for expression in (dict(kind=2, binding='n1', name='id', children=[], cypher='n1.id'),
                           dict(kind=4, binding='', name='RANDOM', children=[], cypher='random()')):
            modified = copy.deepcopy(use)
            modified['remaining_filters'] = [expression]
            with self.assertRaises(ValueError):
                rewrite_recursive_path_cut_use(modified, candidate['id'], proof, parts)

    def test_optional_empty_matches_and_repeated_paths_preserve_distinct_message_sets(self):
        # Multiple posts/paths, overlapping author sets, repeated outer rows,
        # and a forum/person pair with no match all retain identical results.
        paths = [('f', 'm1'), ('f', 'm1'), ('f', 'm2'), ('g', 'm1')]
        creators = [('m1', 'a'), ('m1', 'a'), ('m2', 'b')]
        outer = [('f', 'a'), ('f', 'a'), ('f', 'b'), ('f', 'none'), ('g', 'a')]

        def count(rows):
            groups = {}
            padded = []
            for forum, person in outer:
                messages = [message for key, message in rows if key == forum
                            for target, author in creators if target == message and author == person]
                padded.append(bool(messages))
                groups.setdefault(person, set()).update(messages)
            return {person: len(messages) for person, messages in groups.items()}, padded

        self.assertEqual(count(paths), count(set(paths)))
        self.assertEqual(count(paths)[0], {'a': 1, 'b': 1, 'none': 0})


if __name__ == '__main__':
    unittest.main()
