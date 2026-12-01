"""Execute OPTIONAL guards without losing outer edge/scalar values or rows."""
from collections import Counter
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
DIRECTION = '(START_NODE(k)=a AND END_NODE(k)=b)'


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class OptionalOuterGuardExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        commands = [
            'CREATE NODE TABLE Person(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE Message(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE Duplicate(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE KNOWS(FROM Person TO Person)',
            'CREATE REL TABLE LIKES(FROM Person TO Message)',
            'CREATE(:Person {id:1}),(:Person {id:2}),(:Person {id:3})',
            'CREATE(:Message {id:10}),(:Message {id:11}),(:Message {id:12})',
            'CREATE(:Duplicate {id:1}),(:Duplicate {id:2})',
        ]
        # Reciprocal, self-loop and parallel physical edges all remain distinct
        # upstream rows. Person 3 has no matching optional neighbor.
        for source, target in [(1, 1), (1, 2), (1, 2), (2, 1), (2, 3)]:
            commands.append(f'MATCH(a:Person),(b:Person) WHERE a.id={source} AND b.id={target} '
                            'CREATE(a)-[:KNOWS]->(b)')
        for source, message in [(1, 10), (1, 11), (2, 12)]:
            commands.append(f'MATCH(a:Person),(m:Message) WHERE a.id={source} AND m.id={message} '
                            'CREATE(a)-[:LIKES]->(m)')
        prefix = 'MATCH(a:Person)-[k:KNOWS]-(b:Person) '
        suffix = f'RETURN a.id AS source,b.id AS target,{DIRECTION} AS forward,count(m) AS n '
        jobs = {'witness': prefix + f'RETURN a.id AS source,b.id AS target,{DIRECTION} AS forward'}
        for name, guard in [('forward', DIRECTION), ('reverse', 'NOT ' + DIRECTION)]:
            jobs[name] = prefix + 'OPTIONAL MATCH(a)-[:LIKES]->(m:Message) WHERE ' + guard + ' ' + suffix
        jobs['duplicates'] = (prefix + 'MATCH(d:Duplicate) WITH a,b,k,d '
                              'OPTIONAL MATCH(a)-[:LIKES]->(m:Message) WHERE ' + DIRECTION + ' ' + suffix)
        jobs['preprojected_edge_guard'] = (
            prefix + f'WITH a,b,k,{DIRECTION} AS enabled '
            'OPTIONAL MATCH(a)-[:LIKES]->(m:Message) WHERE enabled ' + suffix)
        jobs['unconnected_guard'] = (prefix + 'OPTIONAL MATCH(m:Message) WHERE ' + DIRECTION + ' ' + suffix)
        jobs['empty_right'] = (prefix + 'OPTIONAL MATCH(a)-[:LIKES]->(m:Message) WHERE ' +
                               DIRECTION + ' AND m.id=99 ' + suffix)
        jobs['empty_outer'] = (prefix + 'WHERE a.id=99 OPTIONAL MATCH(a)-[:LIKES]->(m:Message) '
                               'WHERE ' + DIRECTION + ' RETURN count(m) AS n')
        jobs['inner_relationship'] = (
            'MATCH(a:Person) OPTIONAL MATCH(a)-[inner:LIKES]->(m:Message) '
            'WHERE START_NODE(inner)=a RETURN a.id AS id,count(m) AS n ORDER BY id')
        jobs['scalar_three_values'] = (
            "MATCH(a:Person) WITH a,CASE WHEN a.id=1 THEN true WHEN a.id=2 THEN false "
            "ELSE CAST(NULL,'BOOL') END AS enabled "
            'OPTIONAL MATCH(a)-[:LIKES]->(m:Message) WHERE enabled '
            'RETURN a.id AS id,count(m) AS n ORDER BY id')
        jobs['consecutive_same_flag'] = (
            'MATCH(a:Person) WITH a,a.id=1 AS enabled '
            'OPTIONAL MATCH(a)-[:LIKES]->(m:Message) WHERE enabled '
            'OPTIONAL MATCH(a)-[:LIKES]->(n:Message) WHERE enabled '
            'RETURN a.id AS id,count(n) AS n ORDER BY id')
        jobs['same_flag_across_aggregation'] = (
            'MATCH(a:Person) WITH a,a.id=1 AS enabled '
            'OPTIONAL MATCH(a)-[:LIKES]->(m:Message) WHERE enabled '
            'WITH a,enabled,count(m) AS firstCount '
            'OPTIONAL MATCH(a)-[:LIKES]->(n:Message) WHERE enabled '
            'RETURN a.id AS id,firstCount,count(n) AS n ORDER BY id')
        for name, value in [('true', 'true'), ('false', 'false'),
                            ('null', "CAST(NULL,'BOOL')")]:
            jobs['scalar_' + name] = ('WITH ' + value + ' AS enabled OPTIONAL MATCH(m:Message) '
                                      'WHERE enabled RETURN count(m) AS n')
        jobs['mixed_edge_rejected'] = (prefix + 'OPTIONAL MATCH(a)-[:LIKES]->(m:Message) '
                                      'WHERE START_NODE(k)=a OR m.id=10 RETURN count(m) AS n')
        jobs['mixed_aggregate_rejected'] = (
            prefix + 'WITH a,count(k) AS outerCount OPTIONAL MATCH(a)-[:LIKES]->(m:Message) '
            'WHERE m.id>outerCount RETURN count(m) AS n')
        with tempfile.TemporaryDirectory() as directory:
            source, output = Path(directory) / 'input.json', Path(directory) / 'output.json'
            source.write_text(json.dumps({'commands': commands, 'queries': [
                {'id': name, 'cypher': query} for name, query in jobs.items()]}))
            process = subprocess.run([str(RUNNER), str(source), str(output)], capture_output=True,
                                     text=True, timeout=45, env=runner_environment())
            if process.returncode:
                raise AssertionError(process.stdout + process.stderr)
            cls.results = {row['id']: row for row in json.loads(output.read_text())['queries']}

    def rows(self, name):
        row = self.results[name]
        self.assertTrue(row['ok'], row)
        return row['rows']

    def test_direction_guards_preserve_edge_identity_and_duplicate_outer_rows(self):
        witness = Counter(tuple(row) for row in self.rows('witness'))
        self.assertTrue(any(source == target for source, target, forward in witness))
        self.assertTrue(any(count > 1 for count in witness.values()))
        for name in ('forward', 'reverse', 'duplicates', 'preprojected_edge_guard',
                     'unconnected_guard', 'empty_right'):
            with self.subTest(query=name):
                expected = []
                for (source, target, forward), multiplicity in witness.items():
                    enabled = not forward if name == 'reverse' else forward
                    neighbors = 3 if name == 'unconnected_guard' else {1: 2, 2: 1, 3: 0}[source]
                    if name == 'empty_right':
                        neighbors = 0
                    count = multiplicity * neighbors * int(enabled) * (2 if name == 'duplicates' else 1)
                    expected.append([source, target, forward, count])
                self.assertCountEqual(self.rows(name), expected)

    def test_outer_scalar_guards_preserve_false_null_and_empty_input(self):
        self.assertEqual(self.rows('scalar_three_values'), [[1, 2], [2, 0], [3, 0]])
        for name, count in [('true', 3), ('false', 0), ('null', 0)]:
            with self.subTest(value=name):
                self.assertEqual(self.rows('scalar_' + name), [[count]])
        self.assertEqual(self.rows('empty_outer'), [[0]])
        self.assertEqual(self.rows('inner_relationship'), [[1, 2], [2, 1], [3, 0]])

    def test_repeated_outer_flag_keeps_both_optional_stages_and_auxiliary_keys_separate(self):
        self.assertEqual(self.rows('consecutive_same_flag'), [[1, 4], [2, 0], [3, 0]])
        self.assertEqual(self.rows('same_flag_across_aggregation'), [[1, 2, 2], [2, 0, 0], [3, 0, 0]])

    def test_unsupported_mixed_correlation_returns_error_instead_of_missing_column_access(self):
        for name in ('mixed_edge_rejected', 'mixed_aggregate_rejected'):
            with self.subTest(query=name):
                row = self.results[name]
                self.assertFalse(row['ok'], row)
                self.assertIn('unsupported mixed outer/inner correlation', json.dumps(row))


if __name__ == '__main__':
    unittest.main()
