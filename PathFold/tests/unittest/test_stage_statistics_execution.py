"""Validate collected group-domain counts against real NULL/empty execution."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_stage_statistics import stage_boundaries, cardinality_query

ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get('NEUG_INDEX_FIXTURE_RUNNER',
                           ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class StageStatisticsExecutionTests(unittest.TestCase):
    def test_null_group_and_empty_input_counts(self):
        prefix = 'MATCH(p:P) OPTIONAL MATCH(p)-[:R]->(q:Q) '
        cases = [
            (prefix + 'WITH DISTINCT q.x AS x MATCH(r:P) RETURN x,r', [2, 2]),
            (prefix + 'WITH q.x AS x,count(*) AS n ORDER BY n DESC LIMIT 1 RETURN x,n', [2, 2]),
            ('MATCH(p:P) WHERE p.id<0 WITH DISTINCT p.id AS id MATCH(r:P) RETURN id,r', [0, 0]),
            ('MATCH(p:P) WHERE p.id<0 WITH count(*) AS n RETURN n', [1]),
        ]
        commands = ['CREATE NODE TABLE P(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE Q(id INT64,x INT64,PRIMARY KEY(id))',
                    'CREATE REL TABLE R(FROM P TO Q)',
                    'CREATE(:P {id:1}),(:P {id:2}),(:P {id:3})',
                    'CREATE(:Q {id:10,x:7})',
                    'MATCH(p:P),(q:Q) WHERE p.id=1 CREATE(p)-[:R]->(q)']
        queries = []
        for index, (query, expected) in enumerate(cases):
            boundary, = stage_boundaries(query)
            queries.append({'id': str(index), 'cypher': cardinality_query(boundary)})
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            source, output = folder / 'input.json', folder / 'output.json'
            source.write_text(json.dumps({'commands': commands, 'queries': queries}))
            run = subprocess.run([str(RUNNER), str(source), str(output)],
                                 capture_output=True, text=True, timeout=45)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            results = json.loads(output.read_text())['queries']
        self.assertEqual(len(results), len(cases))
        for result, (_, expected) in zip(results, cases):
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['rows'], [expected])


if __name__ == '__main__':
    unittest.main()
