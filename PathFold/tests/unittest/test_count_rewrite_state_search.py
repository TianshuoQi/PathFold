"""A COUNT search keeps distinct bindings but avoids commuting permutations."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from tests.unittest.test_projection_relation_metadata import schema
from myscripts.index_runtime_batches import runner_environment

PROBE = Path(os.environ.get('PATHFOLD_METADATA_PROBE',
    Path(__file__).resolve().parents[2] / 'build/examples/cpp/check_index_rewrites'))
RUNNER = Path(os.environ.get('NEUG_INDEX_FIXTURE_RUNNER',
    Path(__file__).resolve().parents[2] / 'build/tests/unittest/index_rewrite_fixture_runner'))


@unittest.skipUnless(PROBE.is_file(), 'build check_index_rewrites first')
class CountRewriteStateSearch(unittest.TestCase):
    def compile(self, query, *, weighted=False):
        declared = schema()
        if weighted:
            for edge in declared['schema']['edge_types']:
                if edge['type_name'] in ('DB', 'DC'):
                    edge['properties'] = [dict(property_id=0, property_name='n',
                        property_type={'primitive_type': 'DT_SIGNED_INT64'})]
        stats = {'vertex_type_statistics': [{'type_name': n, 'count': 10} for n in ('A', 'B', 'C')],
            'edge_type_statistics': [{'type_name': t['type_name'], 'vertex_type_pair_statistics':
                [{**pair, 'count': 100} for pair in t['vertex_type_pair_relations']]}
                for t in declared['schema']['edge_types']]}
        projection = 'b.id,a.id,COUNT(*)' if weighted else 'b,a'
        definitions = [dict(id=target, fills=[f'FILL {target}() FROM (MATCH (a:A)-[:{source}]->(b:{label}) RETURN {projection})'],
            properties=[], relations=[target]) for target, source, label in (('DB', 'R', 'B'), ('DC', 'S', 'C'))]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'schema.yaml').write_text(yaml.safe_dump(declared, sort_keys=False))
            (root / 'stats.json').write_text(json.dumps(stats))
            (root / 'input.json').write_text(json.dumps({'stats_path': str(root / 'stats.json'),
                'candidates': definitions, 'queries': [{'id': 'original', 'cypher': query}]}))
            process = subprocess.run([str(PROBE), '--compile-only', '--schema', str(root / 'schema.yaml'),
                '--input', str(root / 'input.json'), '--output', str(root / 'output.json')],
                text=True, capture_output=True, timeout=60,
                env={**os.environ, "NEUG_INDEX_REWRITE_SEARCH_MODE": "search"})
            self.assertEqual(process.returncode, 0, process.stderr)
            row = json.loads((root / 'output.json').read_text())['queries'][0]
        self.assertTrue(row['planned'], row)
        self.assertTrue(row['output_contract_preserved'], row)
        search = row['index_rewrite_search']
        self.assertTrue(search['compared'], row)
        self.assertTrue(search['complete'], search)
        self.assertEqual(search['failures'], 0, search)
        self.assertLessEqual(search['selected_work'], search['original_work'])
        return search

    def test_two_orders_of_independent_substitutions_share_one_count_state(self):
        search = self.compile('MATCH (a:A)-[:R]->(b:B), (a)-[:S]->(c:C) RETURN count(*) AS n')
        self.assertEqual(search['alternatives'], 4)

    def test_symmetric_regions_keep_all_bindings_without_replanning_every_renaming(self):
        search = self.compile('MATCH (a:A)-[:R]->(b1:B), (a)-[:R]->(b2:B), '
                              '(a)-[:R]->(b3:B) RETURN count(*) AS n')
        self.assertEqual(search['alternatives'], 4)

    def test_a_predicate_distinguishes_one_of_three_same_type_bindings(self):
        search = self.compile('MATCH (a:A)-[:R]->(b1:B), (a)-[:R]->(b2:B), '
                              '(a)-[:R]->(b3:B) WHERE b1.id > 0 RETURN count(*) AS n')
        self.assertEqual(search['alternatives'], 6)

    def test_ordered_predicates_distinguish_all_three_same_type_bindings(self):
        search = self.compile('MATCH (a:A)-[:R]->(b1:B), (a)-[:R]->(b2:B), '
                              '(a)-[:R]->(b3:B) WHERE b1.id > b2.id AND b2.id > b3.id '
                              'RETURN count(*) AS n')
        self.assertEqual(search['alternatives'], 8)

    def test_total_integer_predicate_retains_bindings_and_deduplicates(self):
        search = self.compile('MATCH (a:A)-[:R]->(b:B), (a)-[:S]->(c:C) '
                              'WHERE a.id > 0 RETURN count(*) AS n')
        self.assertEqual(search['alternatives'], 4)

    def test_division_remains_outside_the_closed_count_state_key(self):
        search = self.compile('MATCH (a:A)-[:R]->(b:B), (a)-[:S]->(c:C) '
                              'WHERE a.id / b.id > 0 RETURN count(*) AS n')
        self.assertEqual(search['alternatives'], 5)

    def test_count_weights_commute_without_losing_repeated_bindings(self):
        search = self.compile('MATCH (a:A)-[:R]->(b1:B), (a)-[:R]->(b2:B), '
                              '(a)-[:R]->(b3:B) RETURN count(*) AS n', weighted=True)
        # Renaming all bindings also renames the first NULL guard and every
        # later presence predicate. The three edge occurrences still multiply.
        self.assertEqual(search['alternatives'], 4)

    def test_different_count_presence_predicates_stay_distinct(self):
        search = self.compile('MATCH (a:A)-[:R]->(b:B), (a)-[:S]->(c:C) '
                              'WHERE a.id > 0 RETURN count(*) AS n', weighted=True)
        self.assertEqual(search['alternatives'], 5)

    @unittest.skipUnless(RUNNER.is_file(), 'build index_rewrite_fixture_runner first')
    def test_actual_deployment_preserves_bag_multiplicity_and_empty_count(self):
        setup = [f'CREATE NODE TABLE {label}(id INT64 PRIMARY KEY)' for label in ('A', 'B', 'C')]
        setup += ['CREATE REL TABLE R(FROM A TO B)', 'CREATE REL TABLE S(FROM A TO C)',
            'CREATE REL TABLE DB(FROM B TO A)', 'CREATE REL TABLE DC(FROM C TO A)',
            'CREATE (:A {id:1}), (:A {id:2})', 'CREATE (:B {id:10}), (:B {id:11})',
            'CREATE (:C {id:20})',
            'MATCH (a:A {id:1}), (b:B) CREATE (a)-[:R]->(b)',
            'MATCH (a:A {id:1}), (b:B {id:10}) CREATE (a)-[:R]->(b)',
            'MATCH (a:A {id:1}), (c:C) CREATE (a)-[:S]->(c)',
            'MATCH (a:A {id:1}), (c:C) CREATE (a)-[:S]->(c)']
        jobs = [
            ('independent', 'MATCH (a:A)-[:R]->(b:B), (a)-[:S]->(c:C) RETURN count(*) AS n', 6),
            ('three_bindings', 'MATCH (a:A)-[:R]->(b1:B), (a)-[:R]->(b2:B), '
                              '(a)-[:R]->(b3:B) RETURN count(*) AS n', 27),
            ('parallel_bindings', 'MATCH (a:A)-[:R]->(b:B), (a)-[:R]->(b) RETURN count(*) AS n', 5),
            ('asymmetric_bindings', 'MATCH (a:A)-[:R]->(b1:B), (a)-[:R]->(b2:B), '
                                   '(a)-[:R]->(b3:B) WHERE b1.id = 11 RETURN count(*) AS n', 9),
            ('ordered_bindings', 'MATCH (a:A)-[:R]->(b1:B), (a)-[:R]->(b2:B) '
                                 'WHERE b1.id < b2.id RETURN count(*) AS n', 2),
            ('empty', 'MATCH (a:A {id:2})-[:R]->(b:B), (a)-[:S]->(c:C) RETURN count(*) AS n', 0)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mode in ('baseline', 'projection', 'count'):
                implicit = mode != 'baseline'
                commands = list(setup)
                if mode == 'count':
                    commands = [command.replace('CREATE REL TABLE DB(FROM B TO A)',
                                 'CREATE REL TABLE DB(FROM B TO A, n INT64)').replace(
                                 'CREATE REL TABLE DC(FROM C TO A)',
                                 'CREATE REL TABLE DC(FROM C TO A, n INT64)') for command in commands]
                    commands += ['FILL DB() FROM (MATCH (a:A)-[:R]->(b:B) RETURN b.id,a.id,COUNT(*))',
                                 'FILL DC() FROM (MATCH (a:A)-[:S]->(c:C) RETURN c.id,a.id,COUNT(*))']
                elif implicit:
                    commands += ['FILL DB() FROM (MATCH (a:A)-[:R]->(b:B) RETURN b,a)',
                                 'FILL DC() FROM (MATCH (a:A)-[:S]->(c:C) RETURN c,a)']
                (root / 'input.json').write_text(json.dumps({'commands': commands,
                    'queries': [{'id': qid, 'cypher': query} for qid, query, _ in jobs]}))
                process = subprocess.run([str(RUNNER), str(root / 'input.json'), str(root / 'output.json')],
                    text=True, capture_output=True, timeout=60,
                    env=runner_environment(implicit_rewrite=implicit))
                self.assertEqual(process.returncode, 0, process.stderr)
                rows = json.loads((root / 'output.json').read_text())['queries']
                self.assertEqual([r['id'] for r in rows], [j[0] for j in jobs])
                for row, (qid, _, expected) in zip(rows, jobs):
                    with self.subTest(query=qid, mode=mode):
                        self.assertTrue(row['ok'], row)
                        self.assertEqual(row['rows'], [[expected]])


if __name__ == '__main__':
    unittest.main()
