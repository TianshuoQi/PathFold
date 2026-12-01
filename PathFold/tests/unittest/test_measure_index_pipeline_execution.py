"""Real tiny-graph controller checks; never open the SF1 database."""
import copy
import os
from pathlib import Path
import tempfile
import unittest

from myscripts import measure_index_pipeline as measure
from myscripts.index_pipeline_catalog import make_pipeline_catalog


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get('NEUG_INDEX_BENCHMARK_RUNNER', ROOT / 'build/examples/cpp/benchmark_index_queries'))


@unittest.skipUnless(RUNNER.is_file(), 'Build benchmark_index_queries')
class PipelineControllerExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.source = self.folder / 'source'
        self.source.mkdir()
        marker = self.source / '.index-runtime-sandbox'
        marker.write_text('owned test fixture setup')
        result = measure.runtime.run_batch(RUNNER, self.source, [], self.folder, 'setup', commands=[
            'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)',
            'CREATE(:PERSON {id:1})', 'CREATE(:PERSON {id:2})', 'CREATE(:PERSON {id:3})',
            'MATCH(a:PERSON {id:1}),(b:PERSON {id:2}) CREATE(a)-[:KNOWS]->(b)'],
            runs=1, warmup=0, timeout=30)
        self.assertEqual(result['process_status'], 0, result)
        marker.unlink()
        self.snapshot = measure.runtime.snapshot(self.source)

    def fixture_catalog(self, manual_weight):
        # Keep the authoritative BI15 consumer and probes; substitute a tiny
        # fixed producer so this exercises the controller without LDBC data.
        pipeline = copy.deepcopy(make_pipeline_catalog()['pipelines']['bi15a'])
        pipeline['producer']['original_update_query'] = 'MATCH(:PERSON)-[k:KNOWS]->(:PERSON) SET k.weight=3.0'
        pipeline['producer']['baseline_build']['ddl'] = 'ALTER TABLE KNOWS ADD IF NOT EXISTS weight DOUBLE DEFAULT 1.0'
        pipeline['validation']['reference_commands'] = [
            'ALTER TABLE KNOWS ADD IF NOT EXISTS ivp_bi15a_original_weight DOUBLE DEFAULT -1.0',
            'FILL KNOWS(ivp_bi15a_original_weight) FROM (MATCH(a:PERSON)-[:KNOWS]->(b:PERSON) RETURN a.id,b.id,3.0)']
        pipeline['manual_materialization']['commands'] = [
            'ALTER TABLE KNOWS ADD IF NOT EXISTS bi15_weight DOUBLE DEFAULT 1.0',
            'FILL KNOWS(bi15_weight) FROM (MATCH(a:PERSON)-[:KNOWS]->(b:PERSON) RETURN a.id,b.id,' + str(manual_weight) + ')']
        pipeline['manual_materialization']['build_order'] = ['fixture-weight']
        pipeline['manual_materialization']['semantic_risk'] = 'Synthetic fixed-weight controller fixture; not an SF1 or production producer qualification'
        return {'format': 'synthetic_pipeline_controller_fixture', 'pipelines': {'bi15a': pipeline}}

    def collect(self, manual_weight):
        requests = [{'id': 'connected', 'template_id': 'bi15a', 'parameters': {'person1Id': 1, 'person2Id': 2},
                     'count': 11, 'parameter_split': 'train'},
                    {'id': 'existing-disconnected', 'template_id': 'bi15a', 'parameters': {'person1Id': 1, 'person2Id': 3},
                     'count': 5, 'parameter_split': 'holdout'}]
        collector = measure.PipelineCollector(RUNNER, self.source, self.folder / 'measurement',
            runs=3, warmup=1, timeout=30, max_weight_rows=10, max_result_rows=10)
        return collector.collect(self.fixture_catalog(manual_weight), requests)

    def test_real_set_fill_validation_and_two_contract_timings(self):
        report = self.collect(3.0)
        row = report['pipelines']['bi15a']
        self.assertEqual(row['status'], 'passed', row)
        self.assertEqual(row['qualification']['manual_vs_reference']['status'], 'passed')
        self.assertEqual(row['qualification']['original_set_vs_reference']['status'], 'passed')
        self.assertEqual(row['qualification']['audit_consumers']['existing_disconnected_bi15_instances'], 1)
        for contract in row['contracts'].values():
            self.assertEqual(contract['summary']['measured_arrivals'], 16)
            self.assertEqual(contract['baseline_post_weight_check']['status'], 'passed')
            for sample in contract['measurements'].values():
                self.assertEqual(sample['baseline']['sample_count'], 3)
                self.assertEqual(sample['manual']['warmup_count'], 1)
        self.assertEqual(measure.runtime.snapshot(self.source), self.snapshot)
        self.assertFalse((self.source / '.index-runtime-sandbox').exists())

    def test_real_weight_difference_rejects_manual_before_timing(self):
        report = self.collect(4.0)
        row = report['pipelines']['bi15a']
        self.assertEqual(row['status'], 'failed', row)
        self.assertEqual(row['qualification']['manual_vs_reference']['mismatch_count'], 1)
        self.assertEqual(row['contracts'], {})
        self.assertEqual(measure.runtime.snapshot(self.source), self.snapshot)


if __name__ == '__main__':
    unittest.main()
