"""Pure metadata cost-comparison regressions; no database execution."""
import copy
from fractions import Fraction
import unittest
from unittest.mock import patch

from myscripts import estimate_fixed_manual_query_costs as m
from tests.unittest.test_estimate_bi_index_costs import SCHEMA, STATS
from tests.unittest.test_estimate_fixed_manual_storage import fixture as catalog_fixture
from tests.unittest.test_index_online_request_costs import model


def policy(qid='q', online=False, requires=('manual-field',)):
    return {'query_id': qid, 'template_id': 'example',
        'baseline': {'cypher': 'MATCH(p:PERSON) RETURN p.id',
                     'online_commands': ['MATCH(p:PERSON) SET p.score=1'] if online else []},
        'selected': {'cypher': 'MATCH(p:PERSON) RETURN p.score', 'online_commands': [], 'requires': list(requires)},
        'read_requires': list(requires), 'retained_dependency_closure': list(requires),
        'pipeline_contract': 'full_request' if online else 'whole_query', 'origin': 'original',
        'required_contracts': []}


def profile(values):
    return {'context': {'request_model': model()},
            'query_costs': {qid: {'baseline': {'value': str(value) if value is not None else None,
                                              'unit': m.UNIT}} for qid, value in values.items()}}


class FixedManualQueryCostTests(unittest.TestCase):
    def test_typed_manual_reads_reject_stale_baselines_before_estimating(self):
        stats = {**STATS, 'selection_statistics': {'version': 1}}
        for version in (None, 'typed-ndv-fd-v1'):
            baseline = profile({'q': 10})
            if version is not None:
                baseline['cost_model_version'] = version
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, 'Cost-model version differs'):
                m.query_report([policy()], {}, stats, baseline, {'q': Fraction(1)})

    def estimate(self, shared, baselines, reads):
        def estimate(plan, text, statistics):
            value = reads[plan['id']]
            if value is None:
                raise ValueError('unpriced plan')
            return {'work': value, 'rows': 1}
        with patch.object(m, 'estimate_plan', side_effect=estimate):
            return m.query_report(shared, {q['query_id']: {'id': q['query_id']} for q in shared},
                STATS, profile(baselines), {q['query_id']: Fraction(2) for q in shared})

    def test_consumer_dispatch_applies_to_ordinary_and_eliminated_pipeline(self):
        result, evidence = self.estimate([policy('plain'), policy('pipeline', online=True)],
                                         {'plain': 20, 'pipeline': 100}, {'plain': 5, 'pipeline': 8})
        self.assertEqual(result['query_costs']['plain']['manual_read_cost'], '6')
        self.assertEqual(result['query_costs']['pipeline']['manual_read_cost'], '9')
        self.assertEqual(result['weighted_selected_work_per_second'], '30')
        for value in evidence.values():
            self.assertEqual(value['complete_request']['producer_source_ids'], [])
            self.assertEqual(value['complete_request']['consumer_dispatch_work'], '1')

    def test_ordinary_equal_plan_does_not_receive_fake_one_unit_benefit(self):
        result, _ = self.estimate([policy()], {'q': 6}, {'q': 5})
        self.assertEqual(result['query_costs']['q']['choice'], 'original_baseline')
        self.assertEqual(result['weighted_benefit_per_second'], '0')

    def test_more_expensive_manual_read_uses_original_baseline_without_removing_units(self):
        result, _ = self.estimate([policy()], {'q': 10}, {'q': 100})
        row = result['query_costs']['q']
        self.assertEqual(row['choice'], 'original_baseline')
        self.assertEqual(row['chosen_cost'], '10')
        self.assertEqual(row['read_requires'], ['manual-field'])
        self.assertEqual(row['manual_read_cost'], '101')

    def test_unknown_manual_read_remains_unknown_with_known_fallback(self):
        result, _ = self.estimate([policy()], {'q': 10}, {'q': None})
        row = result['query_costs']['q']
        self.assertIsNone(row['manual_read_cost'])
        self.assertEqual(row['manual_read_unknown_reason'], 'unpriced plan')
        self.assertEqual(row['chosen_cost'], '10')
        self.assertEqual(result['status'], 'estimated_with_unknown_manual_reads')
        self.assertFalse(row['unknown_read_cost_imputed'])

    def test_unknown_baseline_blocks_whole_workload_benefit(self):
        result, _ = self.estimate([policy()], {'q': None}, {'q': 5})
        self.assertEqual(result['unknown_baselines'], ['q'])
        self.assertIsNone(result['weighted_benefit_per_second'])
        self.assertIsNone(result['estimated_work_reduction_ratio'])
        self.assertEqual(result['status'], 'needs_cost_data')

    def test_retained_producer_is_not_silently_omitted(self):
        shared = policy(online=True)
        shared['selected']['online_commands'] = ['MATCH(p:PERSON) SET p.score=1']
        result, _ = self.estimate([shared], {'q': 100}, {'q': 5})
        self.assertIsNone(result['query_costs']['q']['manual_read_cost'])
        self.assertIn('Retained manual online producer', result['query_costs']['q']['manual_read_unknown_reason'])

    def test_metadata_installs_all_original_derived_units_and_rejects_inventory_loss(self):
        catalog = catalog_fixture()
        schema, specs, order = m.prepare_catalog(catalog, SCHEMA)
        storage = {'catalog_sha256': m.fingerprint(catalog), 'fixed_candidate_ids': list(specs),
            'specifications': copy.deepcopy(specs),
            'storage': {cid: {'estimated_bytes': 10, 'estimated_materialized_rows': 4} for cid in specs},
            'fixed_set_estimated_bytes': 30}
        schema, stats, increments = m.prepare_metadata(catalog, storage, SCHEMA, STATS)
        self.assertEqual(increments[0]['candidate_id'], 'pair')
        edge = next(row for row in stats['edge_type_statistics'] if row['type_name'] == 'PAIR')
        self.assertEqual(sum(p['count'] for p in edge['vertex_type_pair_statistics']), 4)
        self.assertNotIn('PAIR', [row['type_name'] for row in STATS['edge_type_statistics']])
        del storage['storage']['shared']
        with self.assertRaisesRegex(ValueError, 'Every original'):
            m.prepare_metadata(catalog, storage, SCHEMA, STATS)


if __name__ == '__main__':
    unittest.main()
