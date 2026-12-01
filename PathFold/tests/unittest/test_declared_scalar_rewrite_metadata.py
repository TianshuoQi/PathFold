"""Declared scalar projections: bag semantics and compiler metadata only.

The finite models are independent of the implementation's proof walker. They
compare the actual two-hop match bag with a scalar plus an existence bit. The
production checks bind FILL definitions into an in-memory catalog and prepare
original queries; they never execute a FILL, query, or graph database.
"""
from collections import Counter
import copy
from itertools import product
import json
from pathlib import Path
import re
import unittest

import yaml

from myscripts.index_native_materialization import native_realizations
from selection.check_automatic_rewrites import candidate_catalog, declared_base_schema
from tests.unittest import test_production_rewrite_probe as probe_tests


ROOT = Path(__file__).resolve().parents[2]
BI_SCHEMA = ROOT / 'tests/resources/ldbc/configs/graph-bi.yaml'
COUNTRY_CANDIDATE = 'I-c04aab6fe7273f79'
HINT = re.compile(r'/\*\+\s*NEUG_ASSUME_FUNCTIONAL_V1\s+(.*?)\*/', re.DOTALL)
MATCH = ('MATCH (person:PERSON)-[location:ISLOCATEDIN]->(city:PLACE), '
         '(city)-[part:ISPARTOF]->(country:PLACE) ')


def fixture(*, location_types=('ISLOCATEDIN',), incoming_part=False):
    expression = dict(kind=2, binding='country', name='name', children=[],
                      cypher='country.name', type='STRING', nullable=True)
    source = ('MATCH (person:PERSON)-[location:' + '|'.join(location_types) +
              ']->(city:PLACE), (city:PLACE)' +
              ('<-[part:ISPARTOF]-(country:PLACE)' if incoming_part else
               '-[part:ISPARTOF]->(country:PLACE)') +
              ' RETURN person AS key_0, country.name AS value_0')
    candidate = dict(id='I-country', kind=0, definition_key='country-scalar',
        logical_definition_key='country-scalar', keys=['person'],
        nodes=[dict(binding=binding, labels=[label]) for binding, label in
               (('person', 'PERSON'), ('city', 'PLACE'), ('country', 'PLACE'))],
        columns=[dict(kind=0, expression=expression, type='STRING')], predicates=[],
        source_query=source, storage=dict(kind='vertex', unique_key=True,
            preserves_null=True, preserves_group_presence=True, covers_all_keys=True),
        validation=dict(semantic_proof='rule_checked_under_declared_contracts', source_binding='passed'))
    constraints = dict(relationships=[
        dict(types=list(location_types), at_most_one_outgoing=True),
        dict(types=['ISPARTOF'], **{('at_most_one_incoming' if incoming_part else
                                   'at_most_one_outgoing'): True})])
    return dict(candidates=[candidate], uses=[], input=dict(constraints=constraints, queries=[]))


def schema():
    vertices = [dict(type_name=label, type_id=i, primary_keys=['id'], properties=[
        dict(property_id=0, property_name='id', property_type=dict(primitive_type='DT_SIGNED_INT64')),
        dict(property_id=1, property_name='name', property_type=dict(string=dict(var_char=dict(max_length=80))))])
        for i, label in enumerate(('PERSON', 'PLACE'))]
    edges = [dict(type_name=name, type_id=i, properties=[], vertex_type_pair_relations=[
        dict(source_vertex=source, destination_vertex=destination, relation='MANY_TO_MANY')])
        for i, (name, source, destination) in enumerate((
            ('ISLOCATEDIN', 'PERSON', 'PLACE'), ('OTHER_LOCATION', 'PERSON', 'PLACE'),
            ('ISPARTOF', 'PLACE', 'PLACE'), ('KNOWS', 'PERSON', 'PERSON'),
            ('EXTRA', 'PLACE', 'PLACE')))]
    return dict(schema=dict(vertex_types=vertices, edge_types=edges))


def native_definition(enumeration=None, declared=None):
    enumeration = fixture() if enumeration is None else enumeration
    declared = schema() if declared is None else declared
    primary = {v['type_name']: v['primary_keys'][0] for v in declared['schema']['vertex_types']}
    native, accesses, builds, rejected = native_realizations(enumeration, primary)
    if rejected:
        raise AssertionError(rejected)
    candidate = native['candidates'][0]
    augmented, definition = candidate_catalog(declared, candidate, builds[candidate['id']])
    return candidate, accesses[candidate['id']], augmented, definition


def replace_hint(fill, mutate):
    match = HINT.search(fill)
    if match is None:
        raise AssertionError('Generated scalar FILL has no declared functionality contract')
    contract = json.loads(match.group(1))
    mutate(contract)
    return fill[:match.start(1)] + json.dumps(contract, separators=(',', ':')) + fill[match.end(1):]


class DeclaredScalarFiniteModelTests(unittest.TestCase):
    def test_all_two_hop_functional_models_preserve_nulls_filters_and_incoming_bags(self):
        checked = 0
        for located, part_of, names in product(product((None, 0, 1), repeat=2),
                                               product((None, 0, 1), repeat=2),
                                               product((None, '', 'NL'), repeat=2)):
            source = [(person, names[part_of[city]]) for person, city in enumerate(located)
                      if city is not None and part_of[city] is not None]
            stored = {person: (False, None) for person in range(2)}
            for person, value in source:
                stored[person] = (True, value)
            rewritten = [(person, value) for person, (present, value) in stored.items() if present]
            self.assertEqual(Counter(source), Counter(rewritten))
            for predicate in (lambda value: value is None,
                              lambda value: value == '', lambda value: value == 'NL'):
                self.assertEqual(Counter(row for row in source if predicate(row[1])),
                                 Counter(row for row in rewritten if predicate(row[1])))
            for incoming in ((0, 0, 1), (0, 1, 1)):
                joined = [(person, value) for person in incoming
                          for owner, value in source if owner == person]
                scalar_join = [(person, stored[person][1]) for person in incoming if stored[person][0]]
                self.assertEqual(Counter(joined), Counter(scalar_join))
            checked += 1
        self.assertEqual(checked, 729)

    def test_presence_distinguishes_absence_null_and_empty_name(self):
        stored = {0: (False, None), 1: (True, None), 2: (True, '')}
        actual = [(person, value) for person, (present, value) in stored.items() if present]
        self.assertEqual(actual, [(1, None), (2, '')])
        self.assertNotEqual(actual, [(p, value) for p, (_, value) in stored.items() if value is not None])
        self.assertNotEqual(actual, [(p, value) for p, (_, value) in stored.items()])

    def test_unique_destination_and_separate_type_bounds_do_not_preserve_match_bags(self):
        # Different cities can reach the same country; parallel edges can reach
        # the same city. Both have one destination but two original match rows.
        cases = {
            'two_cities_same_country': [(0, 'NL'), (0, 'NL')],
            'parallel_edges_same_country': [(0, 'NL'), (0, 'NL')],
            'one_edge_per_union_member': [(0, 'NL'), (0, 'DE')],
        }
        for name, source in cases.items():
            with self.subTest(counterexample=name):
                scalar = list(dict(source).items())
                self.assertNotEqual(Counter(source), Counter(scalar))


class DeclaredScalarNativeContractTests(unittest.TestCase):
    def test_declared_functionality_keeps_scalar_and_an_independent_presence_column(self):
        enumeration = fixture()
        before = copy.deepcopy(enumeration)
        candidate, access, declared, definition = native_definition(enumeration)
        self.assertEqual(enumeration, before)
        self.assertEqual(candidate['storage']['kind'], 'vertex')
        self.assertEqual(candidate['keys'], ['person'])
        self.assertTrue(candidate['columns'][0]['expression']['nullable'])
        self.assertEqual(candidate['native_physical_realization']['kind'], 'declared_functional_projection_v1')
        self.assertEqual(len(access['value_properties']), 1)
        self.assertIsNotNone(access['presence_property'])
        self.assertEqual(definition['relations'], [])
        self.assertIsNotNone(HINT.search(definition['fills'][0]))
        # A local assumption cannot silently strengthen the base graph schema.
        self.assertTrue(all(pair['relation'] == 'MANY_TO_MANY'
            for edge in declared['schema']['edge_types'] for pair in edge['vertex_type_pair_relations']))

    def test_missing_wrong_direction_or_endpoint_uniqueness_only_preserves_a_bag(self):
        for assumption in ('missing', 'incoming_only', 'unique_endpoints_only'):
            with self.subTest(assumption=assumption):
                enumeration = fixture()
                relation = enumeration['input']['constraints']['relationships'][0]
                relation.pop('at_most_one_outgoing')
                if assumption == 'incoming_only':
                    relation['at_most_one_incoming'] = True
                if assumption == 'unique_endpoints_only':
                    relation['unique_endpoints'] = True
                candidate, access, _, definition = native_definition(enumeration)
                self.assertEqual(candidate['storage']['kind'], 'derived_edge')
                self.assertEqual(candidate['columns'], [])
                self.assertEqual(access['value_properties'], [])
                self.assertIsNone(HINT.search(definition['fills'][0]))

    def test_union_requires_one_joint_bound_not_independent_per_type_bounds(self):
        enumeration = fixture(location_types=('ISLOCATEDIN', 'OTHER_LOCATION'))
        candidate, _, _, _ = native_definition(enumeration)
        self.assertEqual(candidate['storage']['kind'], 'vertex')
        constraints = enumeration['input']['constraints']['relationships']
        constraints[:1] = [dict(types=[name], at_most_one_outgoing=True)
                           for name in ('ISLOCATEDIN', 'OTHER_LOCATION')]
        candidate, _, _, _ = native_definition(enumeration)
        self.assertEqual(candidate['storage']['kind'], 'derived_edge')

    def test_incoming_functionality_is_used_only_when_traversed_backwards(self):
        candidate, _, _, _ = native_definition(fixture(incoming_part=True))
        self.assertEqual(candidate['storage']['kind'], 'vertex')
        enumeration = fixture(incoming_part=True)
        enumeration['input']['constraints']['relationships'][1] = dict(
            types=['ISPARTOF'], at_most_one_outgoing=True)
        candidate, _, _, _ = native_definition(enumeration)
        self.assertEqual(candidate['storage']['kind'], 'derived_edge')


@unittest.skipUnless(probe_tests.PROBE.is_file(), 'build check_index_rewrites first')
class DeclaredScalarRewriteMetadataTests(unittest.TestCase):
    run_probe = probe_tests.ProductionRewriteProbeTests.run_probe

    def check(self, queries, enumeration=None):
        candidate, access, declared, definition = native_definition(enumeration)
        self.assertEqual(candidate['storage']['kind'], 'vertex')
        result, report = self.run_probe([definition], queries, declared_schema=declared)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report['candidates'][0]['registered'], report['candidates'])
        for field in ('opens_database', 'executes_queries', 'executes_fills'):
            self.assertFalse(report[field])
        for row in report['queries']:
            self.assertTrue(row['planned'], row)
            self.assertEqual(row['columns'], row['baseline_columns'])
        return report, access

    def assert_scalar_read(self, row, access):
        self.assertTrue(row['automatic_rewrite_success'], row)
        properties = {read.get('property') for read in row['introduced_reads']}
        self.assertIn(access['value_properties'][0], properties)
        self.assertIn(access['presence_property'], properties)

    def test_original_nullable_value_predicates_implicitly_read_scalar_and_presence(self):
        queries = [dict(id=name, cypher=MATCH + predicate +
                        ' RETURN person.id AS person, country.name AS country',
                        parameter_types={'country': 'STRING'} if name == 'parameter' else {})
                   for name, predicate in (('plain', ''), ('null', 'WHERE country.name IS NULL'),
                       ('empty', "WHERE country.name = ''"), ('parameter', 'WHERE country.name = $country'))]
        report, access = self.check(queries)
        for row in report['queries']:
            self.assert_scalar_read(row, access)
            self.assertFalse(any(read['kind'] == 'relationship' and
                                 read['table'] in ('ISLOCATEDIN', 'ISPARTOF')
                                 for read in row['semantic_reads']))

    def test_upstream_matches_keep_their_multiplicity_when_country_path_is_removed(self):
        query = MATCH.replace('MATCH ', 'MATCH (other:PERSON)-[:KNOWS]->(person:PERSON), ', 1)
        report, access = self.check([dict(id='incoming-bag', cypher=query +
            'RETURN person.id AS person, country.name AS country')])
        row = report['queries'][0]
        self.assert_scalar_read(row, access)
        self.assertIn('KNOWS', {read['table'] for read in row['semantic_reads']
                                if read['kind'] == 'relationship'})

    def test_joint_union_and_backwards_incoming_declarations_reach_production_rewriter(self):
        for enumeration, match in (
                (fixture(location_types=('ISLOCATEDIN', 'OTHER_LOCATION')),
                 MATCH.replace('location:ISLOCATEDIN', 'location:ISLOCATEDIN|OTHER_LOCATION')),
                (fixture(incoming_part=True), MATCH.replace(
                    '(city)-[part:ISPARTOF]->(country:PLACE)',
                    '(city)<-[part:ISPARTOF]-(country:PLACE)'))):
            with self.subTest(match=match):
                report, access = self.check([dict(id='original', cypher=match +
                    'RETURN person.id, country.name')], enumeration)
                self.assert_scalar_read(report['queries'][0], access)

    def test_optional_and_observable_removed_identities_are_not_rewritten(self):
        queries = [
            dict(id='city-value', cypher=MATCH + 'RETURN person.id, city.name, country.name'),
            dict(id='country-identity', cypher=MATCH + 'RETURN person.id, country'),
            dict(id='edge-identity', cypher=MATCH + 'RETURN person.id, location'),
            dict(id='hidden-filter', cypher=MATCH + "WHERE city.name = 'Amsterdam' RETURN country.name"),
            dict(id='hidden-boundary', cypher=MATCH.rstrip() +
                 ', (country)-[:EXTRA]->(other:PLACE) RETURN person.id, country.name, other.id'),
            dict(id='optional', cypher='MATCH (person:PERSON) OPTIONAL ' + MATCH +
                 'RETURN person.id, country.name'),
        ]
        report, _ = self.check(queries)
        for row in report['queries']:
            self.assertFalse(row['automatic_rewrite_success'], row)

    def test_missing_or_wrong_direction_contract_cannot_register_the_scalar(self):
        _, _, declared, original = native_definition()
        for mutation in ('missing', 'wrong-direction', 'wrong-anchor', 'unknown-binding'):
            with self.subTest(mutation=mutation):
                definition = copy.deepcopy(original)
                if mutation == 'missing':
                    definition['fills'][0] = HINT.sub('', definition['fills'][0])
                else:
                    def change(contract):
                        if mutation == 'wrong-anchor':
                            contract['anchor'] = 'country'
                        elif mutation == 'unknown-binding':
                            contract['relationships'][0]['binding'] = 'unbound'
                        else:
                            for relation in contract['relationships']:
                                relation['at_most_one_outgoing'] = False
                                relation['at_most_one_incoming'] = True
                    definition['fills'][0] = replace_hint(definition['fills'][0], change)
                result, report = self.run_probe([definition], [dict(id='original', cypher=MATCH +
                    'RETURN person.id, country.name')], declared_schema=declared)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(report['candidates'][0]['registered'], report['candidates'])
                self.assertFalse(report['queries'][0]['automatic_rewrite_success'], report['queries'][0])


if __name__ == '__main__':
    unittest.main()
