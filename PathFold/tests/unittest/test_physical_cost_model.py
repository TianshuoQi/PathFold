"""Independent accounting expectations and refusal of incomplete physical costs."""
import copy
import unittest

from myscripts import index_physical_cost_model as physical
from myscripts.estimate_bi_index_costs import Statistics, estimate_plan, validate_probe_preparation


def trace(entries):
    return {'version': physical.FEATURE_VERSION, 'source': 'successful_operator_builders',
            'scope': 'top_level_pipeline', 'complete': True, 'executes_queries': False,
            'physical_plan': {'fixture': 'structural'},
            'node_count': sum(len(row['consumed_node_ids']) for row in entries), 'operators': entries}


def entry(name, nodes, features=None):
    return {'operator': name, 'consumed_node_ids': nodes, 'features': features or {},
            'has_opaque_nested_pipeline': False, 'input_slots': [], 'output_slots': []}


class PhysicalModelTest(unittest.TestCase):
    def setUp(self):
        self.stats = Statistics({'vertex_type_statistics': [{'type_name': 'PERSON', 'count': 10}],
                                 'edge_type_statistics': [],
                                 'selection_statistics': {'cost_model_version': physical.MODEL_VERSION}})
        self.cypher = 'structural test query'

    def plan(self, entries, observations=None):
        features = trace(entries)
        if observations is not None:
            signature = physical.physical_signature(features)
            record = {'physical_signature': signature,
                      'query_sha256': physical.query_fingerprint(self.cypher),
                      'statistics_fingerprint': physical.statistics_fingerprint(self.stats),
                      'dataset_fingerprint': 'tiny-graph-snapshot-1', 'method': 'independent_exact_count',
                      'stages': {str(i): dict(value, operator=entries[i]['operator'],
                                            consumed_node_ids=entries[i]['consumed_node_ids'])
                                 for i, value in enumerate(observations)}}
            self.stats.selection_statistics['physical_stage_statistics'] = {signature: record}
        return {'ok': True, 'cost': 99999, 'cardinality': 99999, 'physical_features': features}

    def test_fused_span_is_charged_once_without_expanded_rows(self):
        fused = entry('FilteredNeighborPairCountOpr', [0, 1, 2, 3],
                      {'rollup': False, 'materializes_expanded_rows': False})
        plan = self.plan([fused], [{'input_rows': 10, 'target_domain_rows': 20,
                                  'edges_visited': 30, 'counter_updates': 12, 'output_rows': 4,
                                  'bytes_read': 160, 'output_bytes': 96}])
        result = estimate_plan(plan, self.cypher, self.stats)
        # 20 predicates + 10 input rows + 30 edges + 12 updates + 20 read units
        # + (96 output bytes + 20-byte target bitmap)/8 + 12 hash probes + 4
        # insertions + 4 groups = 126.5, rounded only after summing all stages.
        self.assertEqual(result['work'], 127)
        self.assertEqual(result['rows'], 4)
        self.assertEqual(len(result['physical_stages']), 1)
        self.assertEqual(result['operator_counts'], {'FilteredNeighborPairCountOpr': 1})
        self.assertEqual(result['cost_unit'], physical.COST_UNIT)
        self.assertEqual(result['model_version'], physical.MODEL_VERSION)
        self.assertFalse(result['supports_time_prediction'])

    def test_overlapping_fused_nodes_reject_double_charge(self):
        nodes = [entry('SinkOpr', [0, 1]), entry('SinkOpr', [1])]
        plan = self.plan(nodes, [{'input_rows': 0, 'output_rows': 0, 'output_bytes': 0}] * 2)
        with self.assertRaisesRegex(ValueError, 'Overlapping'):
            estimate_plan(plan, self.cypher, self.stats)

    def test_missing_provenance_and_changed_parameters_reject(self):
        plan = self.plan([entry('SinkOpr', [0])],
                         [{'input_rows': 2, 'output_rows': 2, 'output_bytes': 0}])
        with self.assertRaisesRegex(ValueError, 'query_sha256'):
            estimate_plan(plan, self.cypher + ' changed', self.stats)
        self.stats.parameter_values = {'country': 'other'}
        with self.assertRaisesRegex(ValueError, 'statistics_fingerprint'):
            estimate_plan(plan, self.cypher, self.stats)

    def test_numeric_type_alone_does_not_prove_topn_dispatch(self):
        stage = entry('ProjectOrderByOprBeta', [0, 1], {'upper': 5, 'first_key_type': 'INT64'})
        row = {'input_rows': 100, 'output_rows': 5, 'sort_comparisons': 230,
               'expression_evaluations': 100, 'bytes_read': 800, 'output_bytes': 40}
        plan = self.plan([stage], [row])
        with self.assertRaisesRegex(ValueError, 'runtime strategy'):
            estimate_plan(plan, self.cypher, self.stats)
        row.update(sort_strategy='numeric_topn', runtime_capability_proof='non-null numeric column fixture')
        plan = self.plan([stage], [row])
        self.assertEqual(estimate_plan(plan, self.cypher, self.stats)['work'], 535)

    def test_unknown_operator_and_nested_pipeline_remain_unknown(self):
        for stage, reason in ((entry('UnknownOpr', [0]), 'Unsupported physical operator'),
                              (dict(entry('SinkOpr', [0]), has_opaque_nested_pipeline=True), 'Nested pipeline')):
            with self.subTest(reason=reason):
                plan = self.plan([stage], [{'input_rows': 0, 'output_rows': 0, 'output_bytes': 0}])
                with self.assertRaisesRegex(ValueError, reason):
                    estimate_plan(plan, self.cypher, self.stats)

    def test_no_trace_is_not_replaced_with_legacy_logical_cost(self):
        with self.assertRaisesRegex(ValueError, 'actual-builder'):
            estimate_plan({'ok': True, 'operators': {'type': 'SCAN_NODE_TABLE', 'cardinality': 10}},
                          self.cypher, self.stats)

    def test_automatic_scan_identity_project_and_sink_need_no_observations(self):
        scan = entry('ScanWithGPredOpr', [0], {'scan_domains': ['PERSON'],
                                             'has_scan_predicate': False, 'has_index_predicate': False})
        scan['output_slots'] = [{'slot': 0, 'type': 'VERTEX'}]
        project = entry('ProjectOpr', [1], {'project_mappings': [
            {'expr': {'operators': [{'var': {'tag': {'id': 0}}}]}, 'alias': 1}]})
        project['input_slots'] = scan['output_slots']
        project['output_slots'] = [{'slot': 1, 'type': 'VERTEX'}]
        plan = self.plan([scan, project, entry('SinkOpr', [2])])
        result = estimate_plan(plan, self.cypher, self.stats)
        # 10 visited vertices, 10 validity bytes, 160 reference output bytes.
        self.assertEqual(result['work'], 32)
        self.assertEqual(result['rows'], 10)
        self.assertEqual(result['physical_stages'][1]['cost'], '0')
        self.assertEqual(result['statistics_provenance']['method'], 'structural_scan_projection_limit_v1')

    def test_automatic_count_assumptions_do_not_apply_to_filters(self):
        scan = entry('ScanWithGPredOpr', [0], {'scan_domains': ['PERSON'],
                                             'has_scan_predicate': True, 'has_index_predicate': False})
        with self.assertRaisesRegex(ValueError, 'unfiltered typed scan'):
            estimate_plan(self.plan([scan]), self.cypher, self.stats)

    def test_negative_nonfinite_and_boolean_counts_are_rejected(self):
        for value in (-1, True, float('inf'), float('nan')):
            plan = self.plan([entry('SinkOpr', [0])],
                             [{'input_rows': value, 'output_rows': 0, 'output_bytes': 0}])
            with self.subTest(value=value), self.assertRaises(ValueError):
                estimate_plan(plan, self.cypher, self.stats)

    def test_old_probe_cannot_silently_ignore_physical_feature_request(self):
        with self.assertRaisesRegex(ValueError, 'actual physical builder'):
            validate_probe_preparation({'queries': [{'id': 'q', 'physical_features': True}]},
                                       {'queries': [{'id': 'q', 'ok': True}]})

    def test_dataset_identity_and_stage_cardinality_are_checked(self):
        self.stats.selection_statistics['dataset_fingerprint'] = 'expected-dataset'
        plan = self.plan([entry('SinkOpr', [0])],
                         [{'input_rows': 5, 'output_rows': 5, 'output_bytes': 0}])
        with self.assertRaisesRegex(ValueError, 'dataset_fingerprint'):
            estimate_plan(plan, self.cypher, self.stats)
        del self.stats.selection_statistics['dataset_fingerprint']
        plan = self.plan([entry('SinkOpr', [0]), entry('SinkOpr', [1])],
                         [{'input_rows': 5, 'output_rows': 5, 'output_bytes': 0},
                          {'input_rows': 1, 'output_rows': 1, 'output_bytes': 0}])
        with self.assertRaisesRegex(ValueError, 'previous output'):
            estimate_plan(plan, self.cypher, self.stats)

    def test_diagnostic_does_not_hide_missing_or_unrequested_jobs(self):
        job = {'queries': [{'id': 'q', 'cypher': self.cypher}]}
        report = physical.price_probe(job, {'complete': True, 'queries': []}, self.stats)
        self.assertFalse(report['complete'])
        self.assertEqual(report['queries'][0]['status'], 'unknown')
        with self.assertRaisesRegex(ValueError, 'Unexpected query IDs'):
            physical.price_probe(job, {'queries': [{'id': 'wrong'}]}, self.stats)


if __name__ == '__main__':
    unittest.main()
