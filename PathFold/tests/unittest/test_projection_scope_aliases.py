"""A shared bound expression can have several distinct live projection names."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get('NEUG_INDEX_REWRITE_FIXTURE_RUNNER',
                            ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class ProjectionScopeAliasExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        commands = [
            'CREATE NODE TABLE City(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE Restaurant(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE HAS_RESTAURANT(FROM City TO Restaurant)',
            'CREATE(:City {id:1}),(:City {id:2}),(:Restaurant {id:10}),(:Restaurant {id:20})',
            'MATCH(y:City),(z:Restaurant) WHERE y.id=1 OR z.id=20 CREATE(y)-[:HAS_RESTAURANT]->(z)',
        ]
        queries = {
            'node': 'MATCH(y:City) WITH y AS a,y AS b WITH a RETURN a.id AS id ORDER BY id',
            'node_star': 'MATCH(y:City) WITH y AS a,y AS b RETURN *',
            'node_with_star': ('MATCH(y:City) WITH y AS a,y AS b WITH * '
                               'RETURN a.id AS aid,b.id AS bid ORDER BY aid'),
            'scalar': ('MATCH(y:City) WITH count(y) AS total '
                       'WITH total AS a,total AS b WITH a RETURN a'),
            'scalar_columns': ('MATCH(y:City) WITH count(y) AS total '
                               'WITH total AS a,total AS b RETURN a,b'),
            'scalar_order_limit': ('MATCH(y:City) WITH count(y) AS total '
                                   'WITH total AS a,total AS b '
                                   'RETURN a,b ORDER BY a LIMIT 1'),
            'relationship': ('MATCH(y:City)-[r:HAS_RESTAURANT]->(z:Restaurant) '
                             'WITH r AS a,r AS b WITH a RETURN count(a) AS n'),
            'relationship_columns': ('MATCH(y:City)-[r:HAS_RESTAURANT]->(z:Restaurant) '
                                     'WITH r AS a,r AS b RETURN a,b'),
            'distinct_node_columns': ('MATCH(y:City)-[:HAS_RESTAURANT]->(:Restaurant) '
                                      'WITH y AS a,y AS b RETURN DISTINCT a,b'),
            'duplicate_properties': ('MATCH(y:City) RETURN y.id AS first,y.id AS second '
                                     'ORDER BY first DESC LIMIT 1'),
            'duplicate_expressions': ('MATCH(y:City) RETURN y.id+1 AS first,y.id+1 AS second '
                                      'ORDER BY first'),
            'star_order': 'WITH 1 AS z,2 AS a,3 AS m RETURN *',
            'quoted_scalar': ('MATCH(y:City) WITH count(y) AS total '
                              'WITH total AS `left total`,total AS `right total` '
                              'WITH `left total` RETURN `left total`'),
            'implicit_property_arithmetic': 'MATCH(y:City) RETURN y.id,y.id+1 ORDER BY y.id',
            'union_post_name': ('WITH 1 AS seed CALL(seed) { RETURN seed AS old '
                                'UNION ALL RETURN seed+1 AS old } '
                                'RETURN old AS renamed ORDER BY renamed'),
        }
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source, output = folder / 'input.json', folder / 'output.json'
            source.write_text(json.dumps({'commands': commands, 'queries': [
                {'id': name, 'cypher': cypher} for name, cypher in queries.items()]}))
            process = subprocess.run([str(RUNNER), str(source), str(output)],
                                     text=True, capture_output=True, timeout=45,
                                     env=runner_environment())
            if process.returncode != 0:
                raise AssertionError(process.stdout + process.stderr)
            cls.results = {row['id']: row for row in json.loads(output.read_text())['queries']}

    def result(self, name):
        row = self.results[name]
        self.assertTrue(row['ok'], row)
        return row

    def test_unaliased_with_keeps_the_requested_node_name(self):
        row = self.result('node')
        self.assertEqual(row['columns'], ['id'])
        self.assertEqual(row['rows'], [[1], [2]])

    def test_stars_preserve_all_scope_names_for_one_node_identity(self):
        row = self.result('node_star')
        self.assertEqual(row['columns'], ['a', 'b'])
        self.assertEqual(len(row['rows']), 2)
        for values in row['rows']:
            self.assertEqual(len(values), 2)
            self.assertIsNotNone(values[0])
            self.assertEqual(values[0], values[1])
    def test_with_star_keeps_shared_property_identity_through_order_by(self):
        carried = self.result('node_with_star')
        self.assertEqual(carried['columns'], ['aid', 'bid'])
        self.assertEqual(carried['rows'], [[1, 1], [2, 2]])

    def test_computed_scalar_keeps_its_requested_input_and_public_column_names(self):
        row = self.result('scalar')
        self.assertEqual(row['columns'], ['a'])
        self.assertEqual(row['rows'], [[2]])
        projected = self.result('scalar_columns')
        self.assertEqual(projected['columns'], ['a', 'b'])
        self.assertEqual(projected['rows'], [[2, 2]])

    def test_relationship_alias_survives_a_later_unaliased_projection(self):
        row = self.result('relationship')
        self.assertEqual(row['columns'], ['n'])
        self.assertEqual(row['rows'], [[3]])

    def test_duplicate_output_slots_survive_distinct_order_and_limit(self):
        scalar = self.result('scalar_order_limit')
        self.assertEqual(scalar['columns'], ['a', 'b'])
        self.assertEqual(scalar['rows'], [[2, 2]])
        for name, count in [('relationship_columns', 3), ('distinct_node_columns', 2)]:
            with self.subTest(query=name):
                row = self.result(name)
                self.assertEqual(row['columns'], ['a', 'b'])
                self.assertEqual(len(row['rows']), count)
                for values in row['rows']:
                    self.assertEqual(len(values), 2)
                    self.assertIsNotNone(values[0])
                    self.assertEqual(values[0], values[1])

    def test_duplicate_property_and_expression_values_keep_both_public_names(self):
        for name, expected in [('duplicate_properties', [[2, 2]]),
                               ('duplicate_expressions', [[2, 2], [3, 3]])]:
            with self.subTest(query=name):
                row = self.result(name)
                self.assertEqual(row['columns'], ['first', 'second'])
                self.assertEqual(row['rows'], expected)

    def test_star_keeps_scope_insertion_order(self):
        row = self.result('star_order')
        self.assertEqual(row['columns'], ['z', 'a', 'm'])
        self.assertEqual(row['rows'], [[1, 2, 3]])

    def test_quoted_variable_uses_decoded_scope_name(self):
        row = self.result('quoted_scalar')
        self.assertEqual(row['columns'], ['left total'])
        self.assertEqual(row['rows'], [[2]])

    def test_unaliased_property_and_arithmetic_names_remain_unchanged(self):
        row = self.result('implicit_property_arithmetic')
        self.assertEqual(row['columns'], ['_0_y.id', '+(_0_y.id,_2_1)'])
        self.assertEqual(row['rows'], [[1, 2], [2, 3]])

    def test_union_post_query_keeps_its_final_public_name(self):
        row = self.result('union_post_name')
        self.assertEqual(row['columns'], ['renamed'])
        self.assertEqual(row['rows'], [[1], [2]])


if __name__ == '__main__':
    unittest.main()
