"""Generate and execute a functional two-ID rewrite of the LSQB Q3 shape.

The schema, query, functional contracts and graphs are self-contained. No saved
experiment artifacts or handwritten rewrite witnesses enter this test. Baseline
and indexed reads use separate databases with implicit FILL rewriting disabled.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from myscripts.index_native_materialization import native_realizations
from myscripts.index_runtime_batches import runner_environment
from myscripts.rewrite_index_query import render_query


ROOT = Path(__file__).resolve().parents[2]
ENGINE = Path(os.environ.get('NEUG_ENUMERATION_ENGINE', ROOT / 'build/examples/cpp/enumerate_bi_history'))
RUNNER = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'
PRIMARY = {'Person': 'PersonId', 'City': 'CityId', 'Country': 'CountryId'}
RELATIONS = [('Person_isLocatedIn_City', 'Person', 'City'),
             ('City_isPartOf_Country', 'City', 'Country'),
             ('Person_knows_Person', 'Person', 'Person')]
# The initially unlabelled country deliberately exercises endpoint catalog
# inference; a later occurrence supplies its explicit Country annotation.
QUERY = '''MATCH (person2:Person)-[:Person_isLocatedIn_City]->(city2:City)
 -[:City_isPartOf_Country]->(country),
 (country:Country)<-[:City_isPartOf_Country]-(city1:City)
 <-[:Person_isLocatedIn_City]-(person1:Person)
 -[:Person_knows_Person]-(person2)-[:Person_knows_Person]-(person3:Person)
 -[:Person_isLocatedIn_City]->(city3:City)-[:City_isPartOf_Country]->(country),
 (person3)-[:Person_knows_Person]-(person1)
RETURN count(*) AS count'''


def schema(functional):
    return {'schema': {
        'vertex_types': [
            {'type_name': label, 'type_id': i,
             'properties': [{'property_id': 0, 'property_name': key,
                             'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}],
             'primary_keys': [key]}
            for i, (label, key) in enumerate(PRIMARY.items())],
        'edge_types': [
            {'type_name': relation, 'type_id': i, 'properties': [],
             'vertex_type_pair_relations': [
                 {'source_vertex': source, 'destination_vertex': destination,
                  'relation': 'MANY_TO_ONE' if functional and i < 2 else 'MANY_TO_MANY'}]}
            for i, (relation, source, destination) in enumerate(RELATIONS)]}}


def enumerate_query(*, functional=True):
    with tempfile.TemporaryDirectory() as directory:
        folder = Path(directory)
        catalog, source, output = (folder / name for name in ('schema.yaml', 'job.json', 'output.json'))
        catalog.write_text(yaml.safe_dump(schema(functional), sort_keys=False))
        job = {
            'schema': str(catalog),
            'constraints': {'exact_arithmetic': False, 'relationships': [
                {'types': [relation], 'at_most_one_outgoing': True}
                for relation, _, _ in RELATIONS[:2]] if functional else []},
            'limits': {'path': 2, 'columns': 2, 'local': 128, 'views': 3,
                       'max_generated': 32768, 'max_combinations': 262144,
                       'complete': False, 'prefixes': False},
            'carriers': [{'kind': 'vertex', 'source_labels': ['Person'],
                          'unique_key': True, 'covers_all_keys': True,
                          'preserves_null': True, 'preserves_group_presence': True,
                          'resolves_destination_id': True}],
            'queries': [{'id': 'q3', 'cypher': QUERY, 'parameter_types': {}}]}
        source.write_text(json.dumps(job))
        process = subprocess.run([str(ENGINE), str(source), str(output)], capture_output=True,
                                 text=True, timeout=45, env=runner_environment())
        if process.returncode:
            raise AssertionError(process.stdout + process.stderr)
        enumeration = json.loads(output.read_text())
        # Native realization uses the same declared constraints as enumeration.
        enumeration['input'] = job
    ids = {c['definition_key']: 'I-' + hashlib.sha256(c['definition_key'].encode()).hexdigest()[:16]
           for c in enumeration['candidates']}
    for candidate in enumeration['candidates']:
        candidate['id'] = ids[candidate['definition_key']]
    for use in enumeration['uses']:
        use['candidate_ids'] = [ids[key] for key in use['definitions']]
        use['query_part'] = enumeration['query_parts'][use.get('query_part_ref', use['source'])]
    return enumeration


def mapping(candidate, identity_count=2):
    nodes = {node['binding']: node for node in candidate['nodes']}
    return (candidate['kind'] == 4 and len(candidate['keys']) == 1
            and nodes[candidate['keys'][0]]['labels'] == ['Person']
            and sorted(node['labels'] for node in nodes.values()) == [['City'], ['Country'], ['Person']]
            and len(candidate['columns']) == identity_count
            and all(column['kind'] == 5 for column in candidate['columns'])
            and any(column['expression']['name'] == 'CountryId'
                    for column in candidate['columns']))


def graph_commands(*, shared_city=False, missing_person_location=False,
                   missing_city_country=False, countries=(1, 1, 1)):
    if len(countries) % 3:
        raise ValueError('Every disjoint triangle needs three people and cities')
    people = range(1, len(countries) + 1)
    commands = [f'CREATE NODE TABLE {label}({key} INT64,PRIMARY KEY({key}))'
                for label, key in PRIMARY.items()]
    for i, (relation, source, destination) in enumerate(RELATIONS):
        multiplicity = ', MANY_ONE' if i < 2 else ''
        commands.append(f'CREATE REL TABLE {relation}(FROM {source} TO {destination}{multiplicity})')
    # Repeated numeric primary keys across distinct labels are intentional.
    commands += [f'CREATE (:{label} {{{key}:{i}}})'
                 for label, key in PRIMARY.items()
                 for i in (people if label != 'Country' else sorted(set(countries)))]
    for person in people:
        if person == 3 and missing_person_location:
            continue
        city = 1 if person == 2 and shared_city else person
        commands.append(f'MATCH(p:Person {{PersonId:{person}}}),(c:City {{CityId:{city}}}) '
                        'CREATE(p)-[:Person_isLocatedIn_City]->(c)')
    for city in people:
        if city == 3 and missing_city_country:
            continue
        country = countries[city - 1]
        commands.append(f'MATCH(c:City {{CityId:{city}}}),(country:Country {{CountryId:{country}}}) '
                        'CREATE(c)-[:City_isPartOf_Country]->(country)')
    for start in range(1, len(countries) + 1, 3):
        for source, destination in ((start, start + 1), (start + 1, start + 2), (start + 2, start)):
            commands.append(f'MATCH(a:Person {{PersonId:{source}}}),(b:Person {{PersonId:{destination}}}) '
                            'CREATE(a)-[:Person_knows_Person]->(b)')
    return commands


@unittest.skipUnless(ENGINE.is_file() and RUNNER.is_file(),
                     'Build enumerate_bi_history and index_rewrite_fixture_runner')
class FunctionalMultiIdentityExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enumeration = enumerate_query()
        native, accesses, builds, rejected = native_realizations(cls.enumeration, PRIMARY)
        candidates = {candidate['id']: candidate for candidate in native['candidates']}
        cls.plans = {}
        for identity_count in (1, 2):
            mappings = {cid for cid, candidate in candidates.items() if mapping(candidate, identity_count)}
            uses = [use for use in native['uses']
                    if len(use['reads']) == 3 and len(use['remaining_relationships']) == 3
                    and all(cid in mappings for cid in use['candidate_ids'])]
            if not uses:
                raise AssertionError({'reason': 'No generated three-read identity mapping',
                                      'identity_count': identity_count, 'mapping_candidates': sorted(mappings),
                                      'coverage': cls.enumeration['coverage'], 'rejected': rejected})
            use = uses[0]
            rendered = render_query(QUERY, [use], accesses, candidates)
            if rendered['status'] != 'rewritten':
                raise AssertionError(rendered)
            commands = [command for cid in sorted(set(use['candidate_ids']))
                        for command in builds[cid]['commands']]
            cls.plans[identity_count] = {'use': use, 'rendered': rendered, 'builds': commands}
        cls.use = cls.plans[2]['use']
        cls.rendered = cls.plans[2]['rendered']
        cls.builds = cls.plans[2]['builds']

    def run_fixture(self, commands, query, *, require_success=True):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source, output = folder / 'job.json', folder / 'output.json'
            source.write_text(json.dumps({'commands': commands,
                                          'queries': [{'id': 'result', 'cypher': query}]}))
            process = subprocess.run([str(RUNNER), str(source), str(output)], capture_output=True,
                                     text=True, timeout=45, env=runner_environment())
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            result = json.loads(output.read_text())['queries'][0]
            if require_success:
                self.assertTrue(result['ok'], result)
            return result

    def compare(self, expected, **graph_options):
        commands = graph_commands(**graph_options)
        baseline = self.run_fixture(commands, QUERY)
        self.assertEqual(baseline['rows'], [[expected]])
        for identity_count, plan in self.plans.items():
            with self.subTest(identity_count=identity_count):
                indexed = self.run_fixture(commands + plan['builds'], plan['rendered']['cypher'])
                self.assertEqual(indexed['rows'], baseline['rows'])
                self.assertEqual(indexed['types'], baseline['types'])
                self.assertEqual(indexed['columns'], baseline['columns'])

    def test_distinct_cities_preserve_all_six_triangle_orientations(self):
        self.compare(6)

    def test_shared_city_preserves_engine_relationship_reuse_semantics(self):
        # bind/read/bind_match.cpp adds self-loop and property predicates only;
        # ordinary nonrecursive MATCH uses homomorphism. TRAIL is an explicit
        # recursive-path mode, not an implicit restriction on these edges.
        self.assertFalse(self.use['edge_identity_predicates'])
        self.compare(6, shared_city=True)

    def test_three_different_countries_cannot_share_one_restored_country(self):
        self.compare(0, countries=(1, 2, 3))

    def test_only_same_country_triangles_survive_all_identity_equalities(self):
        # Include multiple accepted and rejected triangles so retaining only
        # the last lookup's property-map equality cannot accidentally suffice.
        self.compare(12, countries=(1, 1, 1, 2, 2, 2, 1, 1, 2, 2, 3, 3))

    def test_repeated_country_binding_keeps_each_lookup_equality_in_where(self):
        for identity_count, plan in self.plans.items():
            with self.subTest(identity_count=identity_count):
                where = plan['rendered']['cypher'].split('\nWHERE ', 1)[1].split('\nRETURN ', 1)[0]
                self.assertEqual(where.count('`country`.`CountryId` = '), 3)
                for person in ('person1', 'person2', 'person3'):
                    self.assertIn(f'`country`.`CountryId` = `{person}`.', where)

    def test_missing_functional_path_removes_the_triangle(self):
        self.compare(0, missing_person_location=True)

    def test_missing_country_path_with_known_baseline_alias_limitation(self):
        commands = graph_commands(missing_city_country=True)
        indexed = self.run_fixture(commands + self.builds, self.rendered['cypher'])
        self.assertEqual(indexed['rows'], [[0]])
        self.assertEqual(indexed['types'], ['int64_array'])
        self.assertEqual(indexed['columns'], ['count'])
        # The unfactored baseline currently fails while evaluating this empty
        # join. Keep that limitation explicit: this case proves the generated
        # read's mathematical answer, not successful baseline differential
        # execution. Accept a future baseline repair only if its typed result
        # equals the same zero result.
        baseline = self.run_fixture(commands, QUERY, require_success=False)
        if baseline['ok']:
            for field in ('rows', 'types', 'columns'):
                self.assertEqual(indexed[field], baseline[field])
        else:
            error = json.loads(baseline['error'])
            self.assertEqual(error['code'], 1012)
            self.assertIn('alias out of range: 5 >= 4', error['message'])

    def test_mapping_is_not_generated_without_functional_contracts(self):
        enumeration = enumerate_query(functional=False)
        self.assertFalse(any(mapping(candidate, identity_count)
                             for candidate in enumeration['candidates'] for identity_count in (1, 2)))


if __name__ == '__main__':
    unittest.main()
