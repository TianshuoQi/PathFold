"""Runtime differential evidence must retain types lost by plain JSON rows."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class FixtureWireTypesTests(unittest.TestCase):
    def test_real_parameters_preserve_query_text_and_temporal_types(self):
        jobs = [{'id': 'parameters', 'cypher':
                 'MATCH(n:N) WHERE n.id=$id AND n.created=$instant '
                 'RETURN n.id AS id,n.created+$delta AS shifted',
                 'parameters': {'id': 1, 'instant': '2000-01-01', 'delta': '1 day'},
                 'parameter_types': {'id': 'INT64', 'instant': 'TIMESTAMP', 'delta': 'INTERVAL'}}]
        # The timestamp property constrains parameter types during normal
        # preparation; actual values are supplied only to the execution API.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            source, target = path / 'input.json', path / 'output.json'
            source.write_text(json.dumps({'commands': [
                'CREATE NODE TABLE N(id INT64,created TIMESTAMP,PRIMARY KEY(id))',
                "CREATE(:N {id:1,created:CAST('2000-01-01','TIMESTAMP')})"], 'queries': jobs}))
            process = subprocess.run([str(RUNNER), str(source), str(target)], capture_output=True,
                                     text=True, timeout=30, env=runner_environment())
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            row = json.loads(target.read_text())['queries'][0]
        self.assertTrue(row['ok'], row)
        self.assertEqual(row['rows'], [[1, 946771200000]])
        self.assertEqual(row['types'], ['int64_array', 'timestamp_array'])

    def test_scalar_null_nested_and_empty_results_keep_wire_types(self):
        queries = [
            {'id': 'scalar', 'cypher': "MATCH(n:N) OPTIONAL MATCH(n)-[:R]->(m:N) RETURN CAST(1,'INT64') AS number, "
             "CAST('1970-01-01','TIMESTAMP') AS stamp, "
             "m.value AS missing, [1,2] AS items"},
            {'id': 'empty', 'cypher': 'MATCH(n:N) WHERE n.id=99 RETURN n.id AS number'},
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            source, target = path / 'input.json', path / 'output.json'
            source.write_text(json.dumps({'commands': [
                'CREATE NODE TABLE N(id INT64,value DOUBLE,PRIMARY KEY(id))',
                'CREATE REL TABLE R(FROM N TO N)', 'CREATE(:N {id:1})'],
                'queries': queries}))
            result = subprocess.run([str(RUNNER), str(source), str(target)],
                                    capture_output=True, text=True, timeout=30,
                                    env=runner_environment())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = json.loads(target.read_text())['queries']
        self.assertTrue(all(row['ok'] for row in rows), rows)
        self.assertEqual(rows[0]['rows'], [[1, 0, None, [1, 2]]])
        self.assertEqual(rows[0]['types'], ['int64_array', 'timestamp_array',
                                          'double_array', {'list_array': 'int64_array'}])
        self.assertEqual(rows[1]['rows'], [])
        self.assertEqual(rows[1]['types'], ['int64_array'])


if __name__ == '__main__':
    unittest.main()
