"""Collector contracts using synthetic query responses, without database access."""
import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

from selection import collect_model_statistics as collector


class ModelStatisticsCollectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.previous = self.root / 'previous'
        self.previous.mkdir()
        self.output = self.root / 'output'
        self.write(self.previous / 'session.json', {'database': str(self.source)})
        self.write(self.previous / 'requests.json', [{'shared_query_id': 'q',
                    'parameters': {'x': 1.25}, 'parameter_types': {'x': 'DOUBLE'}}])
        schema = {'schema': {'vertex_types': [
            {'type_name': 'P', 'type_id': 0, 'primary_keys': ['id'], 'properties': [
                {'property_name': 'id', 'property_type': {'primitive_type': 'DT_SIGNED_INT64'}},
                {'property_name': 'name', 'property_type': {'string': {}}},
                {'property_name': 'length', 'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}]},
            {'type_name': 'Q', 'type_id': 1, 'properties': []}],
            'edge_types': [{'type_name': 'R', 'type_id': 0, 'vertex_type_pair_relations': [
                {'source_vertex': 'P', 'destination_vertex': 'Q'},
                {'source_vertex': 'Q', 'destination_vertex': 'P'}]}]}}
        (self.source / 'graph.yaml').write_text(yaml.safe_dump(schema))
        self.responses = {'vertex:P': [[10]], 'vertex:Q': [[20]],
            'edge:["R","P","Q"]': [[30]], 'edge:["R","Q","P"]': [[40]],
            'property:P.name': [[None, 2], ['one', 3], ['two', 5]],
            'property:P.length': [[10, 8, 2, 2**63 - 2, 2**63 - 1]]}
        guard = SimpleNamespace(digest='engine-test', verify=lambda **kwargs: None)
        for name, value in (('EngineGuard', guard), ('clone_owned_database', None)):
            patcher = patch.object(collector.runtime, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value))

    def counted(self, *args, **kwargs):
        return {'complete': True, 'process_status': 0,
                'queries': [{'id': q['id'], 'ok': True, 'rows': copy.deepcopy(self.responses[q['id']])}
                            for q in args[2]]}

    def test_all_graph_counts_come_from_same_clone_and_keep_numeric_types(self):
        with patch.object(collector.runtime, 'run_batch', side_effect=self.counted) as run:
            collector.collect(self.previous, self.output)
        stats = json.loads((self.output / 'statistics.json').read_text())
        self.assertEqual(stats['total_vertex_count'], 30)
        self.assertEqual(stats['total_edge_count'], 70)
        pairs = stats['edge_type_statistics'][0]['vertex_type_pair_statistics']
        self.assertEqual([pair['count'] for pair in pairs], [30, 40])
        model = stats['selection_statistics']
        self.assertEqual(model['query_parameters']['q']['x'], 1.25)
        self.assertEqual(model['query_parameter_types']['q'], {'x': 'DOUBLE'})
        self.assertEqual(model['properties']['P']['id']['ndv'], 10)
        self.assertEqual(model['properties']['P']['length']['max'], 2**63 - 1)
        self.assertEqual(model['properties']['P']['length']['type'], 'INT64')
        self.assertEqual(model['properties']['P']['name']['nulls'], 2)
        self.assertEqual(run.call_args.kwargs['timeout'], 600)
        queries = {q['id']: q['cypher'] for q in run.call_args.args[2]}
        self.assertIn('(s:`Q`)-[r:`R`]->(d:`P`)', queries['edge:["R","Q","P"]'])

    def test_noninteger_or_mismatched_counts_do_not_publish_statistics(self):
        self.responses['vertex:P'] = [[True]]
        with patch.object(collector.runtime, 'run_batch', side_effect=self.counted):
            with self.assertRaisesRegex(ValueError, 'integer count'):
                collector.collect(self.previous, self.output)
        self.assertFalse((self.output / 'statistics.json').exists())
        self.assertEqual(json.loads((self.output / 'provenance.json').read_text())['status'], 'failed')

    def test_missing_result_is_not_a_complete_snapshot(self):
        def missing(*args, **kwargs):
            result = self.counted(*args, **kwargs)
            result['queries'].pop()
            return result
        with patch.object(collector.runtime, 'run_batch', side_effect=missing):
            with self.assertRaisesRegex(ValueError, 'mismatched statistics jobs'):
                collector.collect(self.previous, self.output)
        self.assertFalse((self.output / 'statistics.json').exists())

    def test_query_budget_is_checked_before_clone_or_scan(self):
        with patch.object(collector.runtime, 'run_batch') as run, \
                patch.object(collector.runtime, 'clone_owned_database') as clone:
            with self.assertRaisesRegex(ValueError, 'max_queries=1'):
                collector.collect(self.previous, self.output, max_queries=1)
        run.assert_not_called()
        clone.assert_not_called()

    def test_multiple_parameter_instances_cannot_silently_overwrite_one_another(self):
        self.write(self.previous / 'requests.json', [
            {'shared_query_id': 'q', 'parameters': {'x': True}},
            {'shared_query_id': 'q', 'parameters': {'x': 1}}])
        with patch.object(collector.runtime, 'run_batch') as run:
            with self.assertRaisesRegex(ValueError, 'explicit distribution'):
                collector.collect(self.previous, self.output)
        run.assert_not_called()


if __name__ == '__main__': unittest.main()
