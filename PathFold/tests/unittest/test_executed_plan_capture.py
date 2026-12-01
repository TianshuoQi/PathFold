"""Evidence belongs to executed cache entries, including original SET stages."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment

ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get('NEUG_INDEX_BENCHMARK_RUNNER',
                            ROOT / 'build_inc_release/examples/cpp/benchmark_index_queries'))


@unittest.skipUnless(RUNNER.is_file(), 'Build benchmark_index_queries')
class ExecutedPlanCaptureTests(unittest.TestCase):
    def test_recomputed_sum_reads_zero_groups_and_drops_deleted_groups(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / 'database'
            database.mkdir()
            (database / '.index-runtime-sandbox').write_text('owned sum adoption fixture')
            query = 'MATCH(a:A)-[:R]->(b:B) RETURN a.id AS id,SUM(b.score) AS total ORDER BY id'
            environment = {**runner_environment(implicit_rewrite=True),
                           'NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS': '1'}

            def run(name, commands):
                source, output = root / (name + '.json'), root / (name + '-out.json')
                source.write_text(json.dumps(dict(database=str(database), commands=commands,
                    capture_execution_plans=True, warmup=1, runs=2,
                    queries=[dict(id='sum', cypher=query, export_rows=True, ordered=True)])))
                result = subprocess.run([str(RUNNER), str(source), str(output)],
                    capture_output=True, text=True, env=environment, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr[-8000:])
                row = json.loads(output.read_text())['queries'][0]
                self.assertTrue(row['ok'], row)
                return row

            baseline = run('baseline', [
                'CREATE NODE TABLE A(id INT64 PRIMARY KEY, stored_sum DOUBLE, present BOOL DEFAULT false)',
                'CREATE NODE TABLE B(id INT64 PRIMARY KEY, score DOUBLE)',
                'CREATE REL TABLE R(FROM A TO B)',
                'CREATE (:A {id:1}), (:A {id:2}), (:A {id:3})',
                'CREATE ' + ','.join('(:B {id:' + str(i) + ',score:' +
                                    ('1.5' if i % 2 else '-1.5') + '})' for i in range(100)),
                'MATCH(a:A),(b:B) WHERE a.id<3 CREATE(a)-[:R]->(b)'])
            indexed = run('indexed', ['FILL A(stored_sum,present) FROM '
                '(MATCH(a:A)-[:R]->(b:B) RETURN a.id,SUM(b.score),true)'])
            self.assertEqual(baseline['rows'], [[1, 0.0], [2, 0.0]])
            self.assertEqual(indexed['rows'], baseline['rows'])
            for sample in indexed['samples']:
                self.assertIn('stored_sum', sample['execution_plans'][0]['physical_plan'])
            after = run('deleted', ['MATCH(a:A)-[r:R]->(b:B) WHERE a.id=1 DELETE r'])
            self.assertEqual(after['rows'], [[2, 0.0]])

    def test_original_aggregate_uses_materialized_plan_with_equal_results(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / 'database'
            database.mkdir()
            (database / '.index-runtime-sandbox').write_text('owned adoption fixture')
            query = 'MATCH (a:A)-[:R]->(b:B) RETURN a.id AS id, count(*) AS n ORDER BY id'

            def run(name, commands):
                source, output = root / (name + '.json'), root / (name + '-out.json')
                source.write_text(json.dumps(dict(database=str(database), commands=commands,
                    capture_execution_plans=True, warmup=1, runs=2,
                    queries=[dict(id='aggregate', cypher=query, export_rows=True, ordered=True,
                                  capture_logical_plan=True)])))
                result = subprocess.run([str(RUNNER), str(source), str(output)],
                    capture_output=True, text=True, env=runner_environment(implicit_rewrite=True), timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr[-8000:])
                row = json.loads(output.read_text())['queries'][0]
                self.assertTrue(row['ok'], row)
                return row

            baseline = run('baseline', [
                'CREATE NODE TABLE A(id INT64 PRIMARY KEY, selection_count INT64)',
                'CREATE NODE TABLE B(id INT64 PRIMARY KEY)',
                'CREATE REL TABLE R(FROM A TO B)',
                'CREATE (:A {id:1}), (:A {id:2})',
                'UNWIND ' + json.dumps(list(range(10, 110))) + ' AS id CREATE (:B {id:id})',
                'MATCH (a:A),(b:B) CREATE (a)-[:R]->(b)'])
            indexed = run('indexed', ['FILL A(selection_count) FROM '
                '(MATCH (a:A)-[:R]->(b:B) RETURN a.id AS key_0, count(*) AS value_0)'])
            self.assertEqual(baseline['rows'], [[1, 100], [2, 100]])
            self.assertEqual(indexed['rows'], baseline['rows'])
            old = baseline['samples'][0]['execution_plans'][0]
            new = indexed['samples'][0]['execution_plans'][0]
            self.assertNotEqual(old['sha256'], new['sha256'], indexed)
            self.assertIn('selection_count', new['physical_plan'])
            self.assertNotIn('selection_count', old['physical_plan'])

    def execute(self, capture):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / 'database'
            database.mkdir()
            (database / '.index-runtime-sandbox').write_text('owned capture fixture')
            job = dict(database=str(database), capture_execution_plans=capture,
                commands=['CREATE NODE TABLE Item(id INT64 PRIMARY KEY, value INT64)',
                          'CREATE (:Item {id: 1, value: 7})'], warmup=1, runs=2,
                queries=[dict(id='read', cypher='MATCH (n:Item) RETURN n.value AS value', export_rows=True),
                         dict(id='online', online_commands=['MATCH (n:Item) SET n.value = 9'],
                              cypher='MATCH (n:Item) RETURN n.value AS value', export_rows=True)])
            source, output = root / 'input.json', root / 'output.json'
            source.write_text(json.dumps(job))
            result = subprocess.run([str(RUNNER), str(source), str(output)],
                capture_output=True, text=True, env=runner_environment(), timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr[-8000:])
            data = json.loads(output.read_text())
            self.assertTrue(data['complete'])
            for row in data['queries']:
                self.assertTrue(row['ok'], row)
            return data['queries']

    def test_actual_read_and_original_set_plans_survive_cache_hits(self):
        rows = self.execute(True)
        self.assertEqual(rows[0]['rows'], [[7]])
        self.assertEqual(rows[1]['rows'], [[9]])
        for row, count in zip(rows, (1, 2)):
            hashes = []
            self.assertEqual(len(row['samples']), 3)
            for sample in row['samples']:
                self.assertEqual(sample['execution_plan_source'], 'executed_cache_entry')
                self.assertEqual(len(sample['execution_plans']), count)
                for plan in sample['execution_plans']:
                    self.assertTrue(plan['physical_plan'])
                    self.assertEqual(plan['sha256'], hashlib.sha256(plan['physical_plan'].encode()).hexdigest())
                hashes.append(tuple(plan['sha256'] for plan in sample['execution_plans']))
            self.assertEqual(len(set(hashes)), 1)
        self.assertNotEqual(hashes[0][0], hashes[0][1])

    def test_capture_is_optional_and_preserves_results(self):
        rows = self.execute(False)
        self.assertEqual([row['rows'] for row in rows], [[[7]], [[9]]])
        for row in rows:
            for sample in row['samples']:
                self.assertNotIn('execution_plans', sample)


if __name__ == '__main__':
    unittest.main()
