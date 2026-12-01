"""Identity boundaries must preserve nonempty bags and optional-match rows."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_execution_boundaries import preserve_match_boundaries

RUNNER = Path(__file__).resolve().parents[2] / 'build/tests/unittest/index_rewrite_fixture_runner'


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class ExecutionBoundarySemanticsTests(unittest.TestCase):
    def test_nonempty_bags_aggregates_aliases_and_optional_matches(self):
        commands = [
            'CREATE NODE TABLE N(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE R(FROM N TO N)',
            'CREATE (:N {id:1}),(:N {id:2}),(:N {id:3})',
            'MATCH(a:N),(b:N) WHERE a.id=1 AND b.id=2 CREATE(a)-[:R]->(b)',
            'MATCH(a:N),(b:N) WHERE a.id=1 AND b.id=2 CREATE(a)-[:R]->(b)',
            'MATCH(a:N),(b:N) WHERE a.id=2 AND b.id=3 CREATE(a)-[:R]->(b)',
            'MATCH(a:N),(b:N) WHERE a.id=1 AND b.id=3 CREATE(a)-[:R]->(b)',
        ]
        cases = [
            ('MATCH(a:N)-[r:R]->(b:N) WHERE a.id=1 '
             'MATCH(b)-[s:R]->(c:N) WHERE c.id=3 '
             'RETURN a.id,b.id,c.id ORDER BY a.id,b.id,c.id',
             [[1, 2, 3], [1, 2, 3]]),
            ('MATCH(a:N)-[:R]->(b:N) MATCH(b)-[:R]->(c:N) '
             'WITH a,b,count(*) AS paths RETURN a.id,b.id,paths ORDER BY a.id,b.id',
             [[1, 2, 2]]),
            ('MATCH(a:N) WHERE a.id=1 MATCH(a)-[:R]->(b:N) '
             'OPTIONAL MATCH(b)-[:R]->(c:N) WHERE c.id=3 '
             'RETURN a.id,b.id,c.id ORDER BY a.id,b.id,c.id',
             [[1, 2, 3], [1, 2, 3], [1, 3, None]]),
            ('MATCH(n:N) WHERE n.id=1 WITH n AS a MATCH(a)-[:R]->(b:N) '
             'MATCH(c:N) WHERE c.id=b.id RETURN a.id,b.id,c.id ORDER BY a.id,b.id,c.id',
             [[1, 2, 2], [1, 2, 2], [1, 3, 3]]),
        ]
        jobs = []
        for i, (source, _) in enumerate(cases):
            normalized = preserve_match_boundaries(source)
            self.assertNotEqual(source, normalized)
            jobs.extend([{'id': f'{i}-original', 'cypher': source},
                         {'id': f'{i}-bounded', 'cypher': normalized}])
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'input.json').write_text(json.dumps({'commands': commands, 'queries': jobs}))
            result = subprocess.run([str(RUNNER), str(folder / 'input.json'),
                                     str(folder / 'output.json')],
                                    capture_output=True, text=True, timeout=45)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            actual = {q['id']: q for q in json.loads((folder / 'output.json').read_text())['queries']}
            for i, (_, expected) in enumerate(cases):
                with self.subTest(case=i):
                    for suffix in ('original', 'bounded'):
                        value = actual[f'{i}-{suffix}']
                        self.assertTrue(value['ok'], value)
                        self.assertEqual(value['rows'], expected)


if __name__ == '__main__':
    unittest.main()
