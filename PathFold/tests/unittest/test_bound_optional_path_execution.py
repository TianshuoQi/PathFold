"""A fixed OPTIONAL path must retain outer semantics and restrict its seed."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get('NEUG_INDEX_BENCHMARK_RUNNER',
                            ROOT / 'build/examples/cpp/benchmark_index_queries'))
PATH = 'OPTIONAL MATCH(a)-[p:R* WSHORTEST(w)]-(b) '
RETURN = ('RETURN a.id AS source,b.id AS target,'
          'CASE p IS NULL WHEN TRUE THEN -1.0 ELSE cost(p) END AS distance '
          'ORDER BY source,target')


@unittest.skipUnless(RUNNER.is_file(), 'Build benchmark_index_queries')
class BoundOptionalPathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.folder = Path(cls.temporary.name)
        cls.database = cls.folder / 'database'
        cls.database.mkdir()
        (cls.database / '.index-runtime-sandbox').write_text('owned path regression fixture')
        cls.sequence = 0
        commands = [
            'CREATE NODE TABLE N(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE R(FROM N TO N,w DOUBLE)',
            'CREATE(:N {id:1}),(:N {id:2}),(:N {id:3}),(:N {id:4}),'
            '(:N {id:5}),(:N {id:6}),(:N {id:7})',
        ]
        for a, b, weight in ((1, 2, 1.0), (2, 3, 2.0), (1, 3, 5.0),
                             (3, 4, 1.0), (6, 7, 1.0)):
            commands.append(f'MATCH(a:N {{id:{a}}}),(b:N {{id:{b}}}) '
                            f'CREATE(a)-[:R {{w:{weight}}}]->(b)')
        cls.execute([], commands)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    @classmethod
    def execute(cls, queries, commands=()):
        cls.sequence += 1
        source = cls.folder / f'{cls.sequence}-input.json'
        target = cls.folder / f'{cls.sequence}-output.json'
        source.write_text(json.dumps(dict(database=str(cls.database),
            commands=list(commands), queries=queries, runs=1, warmup=0, max_rows=1000)))
        process = subprocess.run([str(RUNNER), str(source), str(target)],
            capture_output=True, text=True, timeout=60, env=runner_environment())
        if process.returncode:
            raise AssertionError(process.stdout + process.stderr)
        output = json.loads(target.read_text())
        if not output['complete'] or not all(row['ok'] for row in output['queries']):
            raise AssertionError(output)
        return output['queries']

    def query(self, cypher, *, parameters=None):
        item = dict(id='q', cypher=cypher, export_rows=True)
        if parameters is None:
            item['capture_logical_plan'] = True
        else:
            item['parameters'] = parameters
        return self.execute([item])[0]

    def test_fixed_endpoints_restrict_build_seed_without_removing_left_join(self):
        result = self.query('MATCH(a:N {id:1}),(b:N {id:3}) ' + PATH + RETURN)
        self.assertEqual(result['rows'], [[1, 3, 3.0]])
        plan = result['logical_plan']
        self.assertIn('Join Type: LEFT', plan)
        self.assertIn('RECURSIVE_EXTEND', plan)
        # Two independent outer lookups plus the repeated source lookup on the
        # OPTIONAL build branch. The old all-source plan has only two.
        self.assertEqual(plan.count('PK_SCAN('), 3, plan)

    def test_missing_and_unreachable_endpoints_preserve_null_extension(self):
        for source, target, expected in ((1, 5, [[1, 5, -1.0]]),
                                         (5, 3, [[5, 3, -1.0]]),
                                         (99, 3, []), (1, 99, [])):
            with self.subTest(source=source, target=target):
                result = self.query(f'MATCH(a:N {{id:{source}}}),(b:N {{id:{target}}}) '
                                    + PATH + RETURN)
                self.assertEqual(result['rows'], expected)

    def test_optional_guard_is_not_replaced_by_the_outer_binding(self):
        for predicate in ('b.id <> 3', 'a.id <> 1', 'a.id = CAST(NULL,"INT64")'):
            with self.subTest(predicate=predicate):
                result = self.query('MATCH(a:N {id:1}),(b:N {id:3}) '
                                    + PATH + 'WHERE ' + predicate + ' ' + RETURN)
                self.assertEqual(result['rows'], [[1, 3, -1.0]])

    def test_duplicate_outer_rows_survive(self):
        result = self.query('MATCH(a:N {id:1}),(b:N {id:3}) '
                            'UNWIND [10,20,10] AS repetition WITH a,b,repetition '
                            + PATH + RETURN)
        self.assertEqual(result['rows'], [[1, 3, 3.0]] * 3)

    def test_cached_parameter_bindings_are_not_frozen_to_the_first_value(self):
        cypher = ('MATCH(a:N {id:CAST($source,"INT64")}),'
                  '(b:N {id:CAST($target,"INT64")}) ' + PATH + RETURN)
        cases = ((1, 3, [[1, 3, 3.0]]), (2, 4, [[2, 4, 3.0]]),
                 (5, 3, [[5, 3, -1.0]]), (99, 3, []), (None, 3, []))
        outputs = self.execute([dict(id=str(i), cypher=cypher, export_rows=True,
                                    parameters=dict(source=a, target=b))
                                for i, (a, b, _) in enumerate(cases)])
        self.assertEqual([row['rows'] for row in outputs], [case[2] for case in cases])

    def test_repeated_in_values_do_not_multiply_optional_matches(self):
        result = self.query('MATCH(a:N) WHERE a.id IN [1,1,2] '
                            'MATCH(b:N {id:3}) ' + PATH + RETURN)
        self.assertEqual(result['rows'], [[1, 3, 3.0], [2, 3, 2.0]])

    def test_unbound_sources_are_not_restricted_to_one_arbitrary_key(self):
        result = self.query('MATCH(a:N),(b:N) ' + PATH + RETURN)
        self.assertNotIn('PK_SCAN(', result['logical_plan'])
        by_pair = {(row[0], row[1]): row[2] for row in result['rows']}
        self.assertEqual(len(result['rows']), 49)
        self.assertEqual(by_pair[1, 3], 3.0)
        self.assertEqual(by_pair[2, 4], 3.0)
        self.assertEqual(by_pair[5, 3], -1.0)


if __name__ == '__main__':
    unittest.main()
