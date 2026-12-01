"""Physical relationship identities survive optional joins and mixed labels."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment


RUNNER = Path(__file__).resolve().parents[2] / 'build/tests/unittest/index_rewrite_fixture_runner'


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class RelationshipDistinctIdentityTests(unittest.TestCase):
    def test_parallel_edges_mixed_labels_repeated_witnesses_and_null_groups(self):
        commands = [
            'CREATE NODE TABLE N(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE A(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE B(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE W(FROM N TO N)',
            'CREATE REL TABLE C(FROM N TO A,FROM N TO B)',
            'CREATE REL TABLE L(FROM N TO A,FROM N TO B)',
            'CREATE(:N {id:1}),(:N {id:2}),(:N {id:3}),(:N {id:4}),(:N {id:5})',
            'CREATE(:A {id:10}),(:A {id:11}),(:B {id:10})',
        ]
        for _ in range(2):
            commands.append('MATCH(a:N {id:1}),(b:N {id:2}) CREATE(a)-[:W]->(b)')
        for label, key in (('A', 10), ('A', 11), ('B', 10)):
            commands.append(f'MATCH(n:N {{id:2}}),(m:{label} {{id:{key}}}) CREATE(n)-[:C]->(m)')
        for person, label, key in ((3, 'A', 10), (3, 'A', 10), (4, 'A', 10),
                                   (3, 'A', 11), (3, 'B', 10)):
            commands.append(f'MATCH(n:N {{id:{person}}}),(m:{label} {{id:{key}}}) CREATE(n)-[:L]->(m)')
        prefix = ('MATCH(root:N) WHERE root.id IN [1,5] '
                  'WITH root ORDER BY root.id DESC '
                  'OPTIONAL MATCH(root)-[:W]->(owner:N) '
                  'OPTIONAL MATCH(owner)-[:C]->(item:A:B)<-[edge:L]-(reader:N) ')
        jobs = [
            {'id': 'groups', 'cypher': prefix + 'RETURN root.id AS id,count(DISTINCT edge) AS n,'
             'count(edge) AS bag ORDER BY id'},
            {'id': 'nonnull', 'cypher': prefix + 'WITH root,edge WHERE edge IS NOT NULL '
             'RETURN root.id AS id,count(DISTINCT edge) AS n ORDER BY id'},
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            source, output = path / 'input.json', path / 'output.json'
            source.write_text(json.dumps({'commands': commands, 'queries': jobs}))
            result = subprocess.run([str(RUNNER), str(source), str(output)], capture_output=True,
                                    text=True, timeout=30, env=runner_environment())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            results = json.loads(output.read_text())['queries']
        self.assertTrue(all(row['ok'] for row in results), results)
        self.assertEqual(results[0]['rows'], [[1, 5, 10], [5, 0, 0]])
        self.assertEqual(results[1]['rows'], [[1, 5]])
        self.assertEqual(results[0]['types'], ['int64_array'] * 3)


if __name__ == '__main__':
    unittest.main()
