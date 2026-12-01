"""Declared scalar realization tests; no database, DDL or FILL is executed."""
import copy
import json
from pathlib import Path
import unittest

from myscripts.index_native_functional_projection import functional_projection_realization
from myscripts.index_native_materialization import (
    native_realizations, physical_realization, physical_source_enumeration,
)


ROOT = Path(__file__).resolve().parents[2]


def fixture(*, incoming=False, union=False):
    types = ['Located', 'OtherLocated'] if union else ['Located']
    pattern = ('(city:City)<-[located:' + '|'.join(types) + ']-(person:Person)' if incoming else
               '(person:Person)-[located:' + '|'.join(types) + ']->(city:City)')
    source = ('MATCH (city:City)-[part:PartOf]->(country:Country), ' + pattern +
              '\nRETURN person AS key_0, country.name AS value_0')
    candidate = dict(id='I-functional', kind=0, definition_key='logical-functional',
        logical_definition_key='logical-functional', keys=['person'],
        nodes=[dict(binding=binding, labels=[label]) for binding, label in
               (('person', 'Person'), ('city', 'City'), ('country', 'Country'))],
        columns=[dict(kind=0, type='STRING', expression=dict(kind=2, binding='country',
            name='name', type='STRING', nullable=True, children=[], cypher='country.name'))],
        predicates=[], source_query=source,
        storage=dict(kind='vertex', unique_key=True, preserves_group_presence=True, preserves_null=True),
        validation=dict(semantic_proof='rule_checked_under_declared_contracts'))
    constraints = dict(relationships=[dict(types=types, at_most_one_outgoing=True),
                                     dict(types=['PartOf'], at_most_one_outgoing=True)])
    return candidate, constraints


class NativeFunctionalProjectionTests(unittest.TestCase):
    def assert_no_scalar(self, candidate, constraints):
        unchanged, proof = functional_projection_realization(candidate, constraints)
        self.assertIsNone(proof)
        self.assertEqual(unchanged, candidate)

    def test_joint_source_row_functionality_preserves_nullable_scalar(self):
        original, constraints = fixture()
        before = copy.deepcopy(original)
        candidate, proof = physical_realization(original, constraints=constraints)
        self.assertEqual(original, before)
        self.assertEqual(proof['kind'], 'declared_functional_projection_v1')
        self.assertEqual(candidate['storage']['kind'], 'vertex')
        self.assertEqual(candidate['keys'], ['person'])
        self.assertEqual(candidate['columns'], original['columns'])
        self.assertEqual(candidate['physical_definition_key'], candidate['definition_key'])
        self.assertNotEqual(candidate['definition_key'], original['definition_key'])
        self.assertEqual(candidate['enumerated_definition_key'], original['definition_key'])
        self.assertTrue(candidate['storage']['preserves_null'])
        self.assertEqual(candidate['storage']['presence_encoding'], 'boolean')
        self.assertTrue(proof['preserves_source_rows'])
        self.assertEqual(proof['declared_functional_contract']['anchor'], 'person')

    def test_incoming_text_arrow_uses_actual_outgoing_direction(self):
        original, constraints = fixture(incoming=True)
        candidate, proof = physical_realization(original, constraints=constraints)
        self.assertEqual(proof['kind'], 'declared_functional_projection_v1')
        located = next(e for e in proof['source_edges'] if e['binding'] == 'located')
        self.assertEqual((located['source'], located['destination']), ('person', 'city'))
        self.assertIn('<-[located:Located]-', candidate['source_query'])

    def test_incoming_uniqueness_is_used_when_anchor_is_destination(self):
        original, constraints = fixture()
        original['keys'] = ['country']
        original['columns'][0]['expression']['binding'] = 'person'
        original['columns'][0]['expression']['cypher'] = 'person.name'
        original['source_query'] = original['source_query'].replace(
            'RETURN person AS key_0, country.name AS value_0',
            'RETURN country AS key_0, person.name AS value_0')
        self.assert_no_scalar(original, constraints)
        for declaration in constraints['relationships']:
            declaration['at_most_one_incoming'] = declaration.pop('at_most_one_outgoing')
        _, proof = functional_projection_realization(original, constraints)
        self.assertIsNotNone(proof)

    def test_no_declaration_retains_parallel_endpoint_bag(self):
        original, _ = fixture()
        candidate, proof = physical_realization(original)
        self.assertEqual(proof['kind'], 'fixed_endpoint_pair_bag_v1')
        self.assertEqual(candidate['storage']['kind'], 'derived_edge')
        self.assertFalse(candidate['storage']['unique_key'])
        self.assertNotIn('NEUG_ASSUME_FUNCTIONAL', candidate['source_query'])

    def test_distinct_neighbor_and_unique_property_do_not_prove_source_rows(self):
        original, _ = fixture()
        for constraints in (
            dict(relationships=[dict(types=['Located', 'PartOf'], unique_endpoints=True)]),
            dict(unique_properties={'Country': ['name']}),
            dict(relationships=[dict(types=['Located'], at_most_one_outgoing=True)]),
        ):
            with self.subTest(constraints=constraints):
                self.assert_no_scalar(original, constraints)

    def test_independent_type_uniqueness_does_not_prove_union(self):
        original, constraints = fixture(union=True)
        _, proof = functional_projection_realization(original, constraints)
        self.assertIsNotNone(proof)
        constraints['relationships'][:1] = [
            dict(types=['Located'], at_most_one_outgoing=True),
            dict(types=['OtherLocated'], at_most_one_outgoing=True)]
        self.assert_no_scalar(original, constraints)

    def test_joint_superset_declaration_safely_proves_subset(self):
        original, constraints = fixture()
        constraints['relationships'][0]['types'].append('OtherLocated')
        _, proof = functional_projection_realization(original, constraints)
        self.assertIsNotNone(proof)
        location = next(e for e in proof['declared_functional_contract']['relationships']
                        if e['binding'] == 'located')
        self.assertEqual(location['types'], ['Located'])

    def test_boolean_flags_are_strict(self):
        for value in (False, 1, 0, 'true', 'false', None, [], {}):
            with self.subTest(value=value):
                original, constraints = fixture()
                constraints['relationships'][0]['at_most_one_outgoing'] = value
                self.assert_no_scalar(original, constraints)

    def test_malformed_declarations_cannot_supply_a_proof(self):
        original, constraints = fixture()
        for bad in (None, [], {'relationships': {}}, {'relationships': [None]},
                    {'relationships': [{'types': 'Located', 'at_most_one_outgoing': True}]},
                    {'relationships': [{'types': ['Located', 'Located'], 'at_most_one_outgoing': True}]}):
            with self.subTest(constraints=bad):
                self.assert_no_scalar(original, bad)

    def test_every_edge_needs_directional_row_uniqueness_even_between_known_nodes(self):
        original, constraints = fixture()
        original['source_query'] = original['source_query'].replace('\nRETURN',
            ', (person:Person)-[extra:Extra]->(country:Country)\nRETURN')
        constraints['relationships'].append(dict(types=['Extra'], unique_endpoints=True))
        self.assert_no_scalar(original, constraints)
        constraints['relationships'][-1]['at_most_one_outgoing'] = True
        _, proof = functional_projection_realization(original, constraints)
        self.assertIsNotNone(proof)

    def test_disconnected_functional_component_does_not_become_scalar(self):
        original, constraints = fixture()
        original['nodes'].extend([dict(binding='x', labels=['Person']), dict(binding='y', labels=['City'])])
        original['source_query'] = original['source_query'].replace('\nRETURN',
            ', (x:Person)-[disconnected:Located]->(y:City)\nRETURN')
        self.assert_no_scalar(original, constraints)

    def test_unsupported_or_unverified_source_shapes_keep_existing_lowering(self):
        original, constraints = fixture()
        sources = [
            original['source_query'].replace('RETURN ', 'RETURN DISTINCT '),
            original['source_query'].replace('MATCH ', 'OPTIONAL MATCH ', 1),
            original['source_query'].replace('[part:PartOf]', '[part:PartOf*1..2]'),
            original['source_query'].replace('\nRETURN', ' WHERE country.name IS NOT NULL\nRETURN'),
            original['source_query'].replace('country.name AS', 'coalesce(country.name, \'\') AS'),
            original['source_query'].replace('\nRETURN', ' WITH person,country\nRETURN'),
            original['source_query'].replace('person AS key_0', 'city AS key_0'),
            original['source_query'].replace('[located:Located]', '[part:Located]'),
            original['source_query'].replace('(city:City)', '(city:OtherCity)', 1),
        ]
        for source in sources:
            with self.subTest(source=source):
                changed = copy.deepcopy(original)
                changed['source_query'] = source
                self.assert_no_scalar(changed, constraints)

    def test_multi_label_domain_is_rejected(self):
        original, constraints = fixture()
        original['nodes'][0]['labels'].append('OtherPerson')
        self.assert_no_scalar(original, constraints)

    def test_hint_escapes_comment_terminator_inside_identifier(self):
        original, constraints = fixture()
        original['source_query'] = original['source_query'].replace('Located', '`Loc*/ated`')
        constraints['relationships'][0]['types'] = ['Loc*/ated']
        candidate, proof = functional_projection_realization(original, constraints)
        self.assertIsNotNone(proof)
        comment = candidate['source_query'].split('/*+ NEUG_ASSUME_FUNCTIONAL_V1 ', 1)[1]
        self.assertEqual(comment.count('*/'), 1)
        self.assertIn('Loc*\\/ated', comment)
        self.assertEqual(json.loads(comment.split(' */', 1)[0]), proof['declared_functional_contract'])

    def test_realizations_keep_presence_and_existing_logical_read_mapping(self):
        original, constraints = fixture()
        use = dict(candidate_ids=[original['id']], definitions=[original['definition_key']],
                   reads=[dict(optional=False, columns={'country.name': 0})])
        enumeration = dict(candidates=[original], uses=[use], input=dict(constraints=constraints))
        before = copy.deepcopy(enumeration)
        native, accesses, builds, rejected = native_realizations(enumeration, dict(Person='id'))
        self.assertEqual(enumeration, before)
        self.assertFalse(rejected)
        candidate = native['candidates'][0]
        access, build = accesses[candidate['id']], builds[candidate['id']]
        self.assertEqual(access['native_kind'], 'vertex')
        self.assertEqual(access['presence_property'], 'iv_functional-native_present')
        self.assertEqual(native['uses'][0]['reads'], use['reads'])
        self.assertNotIn('native_lowering_error', native['uses'][0])
        self.assertEqual(len(build['commands']), 3)
        self.assertIn('BOOL DEFAULT false', build['commands'][1])
        fill = build['commands'][2]
        self.assertLess(fill.index('MATCH '), fill.index('NEUG_ASSUME_FUNCTIONAL_V1'))
        self.assertLess(fill.index('NEUG_ASSUME_FUNCTIONAL_V1'), fill.index('RETURN '))
        self.assertIn('RETURN person.`id`, country.name, true', fill)

    def test_cost_source_and_native_build_use_identical_physical_identity(self):
        original, constraints = fixture()
        enumeration = dict(candidates=[original], uses=[], input=dict(constraints=constraints))
        planned = physical_source_enumeration(enumeration)['candidates'][0]
        native, _, _, rejected = native_realizations(enumeration, dict(Person='id'))
        self.assertFalse(rejected)
        self.assertEqual(planned['source_query'], native['candidates'][0]['source_query'])
        self.assertEqual(planned['physical_definition_key'], native['candidates'][0]['physical_definition_key'])
        fallback = physical_source_enumeration(enumeration, constraints={})['candidates'][0]
        self.assertNotEqual(planned['physical_definition_key'], fallback['physical_definition_key'])
        changed = copy.deepcopy(constraints)
        changed['relationships'][0]['at_most_one_incoming'] = True
        altered = physical_source_enumeration(enumeration, constraints=changed)['candidates'][0]
        self.assertNotEqual(planned['physical_definition_key'], altered['physical_definition_key'])


if __name__ == '__main__':
    unittest.main()
