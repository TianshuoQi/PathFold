import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from selection.estimate import priced_problem
from selection.hetionet_cost_choice_experiment import model_cost, reconcile, revised_problem, reuse_materialization, runtime_cost_audit, score, validate_catalog_score
from selection.select import digest, save
from selection.tests.test_coverage_provenance import fixture


def observed(cost, baseline=100):
    return {'cost': cost, 'baseline_cost': baseline, 'evidence': '/compiler/catalog', 'rewrite_steps': 2}


class ImplicitProductionCostTests(unittest.TestCase):
    def problem(self):
        return {'queries': [{'id': 'q', 'baseline_cost': 100, 'plans': [
            {'id': 'a', 'requires': ['a'], 'cost': 50},
            {'id': 'ab', 'requires': ['a', 'b'], 'cost': 30}]}]}

    def test_model_uses_best_available_subset_including_baseline(self):
        query = self.problem()['queries'][0]
        self.assertEqual(model_cost(query, []), 100)
        self.assertEqual(model_cost(query, ['b']), 100)
        self.assertEqual(model_cost(query, ['a', 'c']), 50)
        self.assertEqual(model_cost(query, ['a', 'b', 'c']), 30)

    def test_deployed_superset_missing_cheaper_subset_is_a_failure(self):
        original = self.problem()
        _, audit = reconcile(original, {(('a', 'b', 'c'), 'q'): observed(40)})
        self.assertEqual(audit['status'], 'failed')
        self.assertEqual(audit['regressions'][0]['model_cost'], '30')
        self.assertEqual(audit['regressions'][0]['production_cost'], '40')
        self.assertEqual(original, self.problem())

    def test_new_cheaper_catalog_requires_resolving_and_full_alignment(self):
        original = self.problem()
        updated, audit = reconcile(original, {(('a', 'b', 'c'), 'q'): observed(20)})
        self.assertEqual(audit['status'], 'extended')
        self.assertEqual(len(audit['additions']), 1)
        self.assertEqual(model_cost(updated['queries'][0], ['a', 'b']), 30)
        self.assertEqual(model_cost(updated['queries'][0], ['a', 'b', 'c']), 20)
        again, audit = reconcile(updated, {(('a', 'b', 'c'), 'q'): observed(20)})
        self.assertEqual(audit['status'], 'passed')
        self.assertEqual(audit['additions'], [])
        self.assertEqual(again, updated)

    def test_baseline_drift_cannot_be_mistaken_for_a_cheaper_index_plan(self):
        _, audit = reconcile(self.problem(), {(('a', 'b'), 'q'): observed(20, baseline=90)})
        self.assertEqual(audit['status'], 'failed')
        self.assertEqual(audit['regressions'][0]['status'], 'baseline_statistics_or_planning_changed')
        self.assertFalse(audit['additions'])

    def test_recompiled_read_subset_is_the_requirement_for_new_plans(self):
        actual = {**observed(20), 'proved_requires': ['b'], 'used_candidates': ['b'],
                  'requires_evidence': '/compiler/minimal-b'}
        updated, audit = reconcile(self.problem(), {(('a', 'b', 'c'), 'q'): actual})
        self.assertEqual(audit['additions'][0]['requires'], ['b'])
        self.assertEqual(audit['additions'][0]['requirement_scope'], 'same_score_recompiled_actual_read_catalog')
        self.assertEqual(model_cost(updated['queries'][0], ['b']), 20)
        with self.assertRaisesRegex(ValueError, 'outside'):
            reconcile(self.problem(), {(('a',), 'q'): actual})

    def test_no_index_is_a_valid_optimal_production_choice(self):
        problem = {'queries': [{'id': 'q', 'baseline_cost': 100, 'plans': [
            {'id': 'expensive', 'requires': ['a'], 'cost': 150}]}]}
        _, audit = reconcile(problem, {(('a',), 'q'): observed(100), ((), 'q'): observed(100)})
        self.assertEqual(audit['status'], 'passed')

    def test_explicit_plan_text_cannot_determine_implicit_subset_cost(self):
        old = priced_problem(*fixture())
        old['queries'][0]['plans'].append({**old['queries'][0]['plans'][0], 'id': 'other-explicit-plan', 'cost': 7})
        before = copy.deepcopy(old)
        prices = {(('view',), 'q'): observed(25)}
        current = revised_problem(old, prices, {'q': observed(100)})
        self.assertEqual([p['cost'] for p in current['queries'][0]['plans']], [25, 25])
        self.assertEqual(current['candidates'], old['candidates'])
        self.assertEqual(current['queries'][0]['baseline_cost'], 100)
        self.assertEqual(current['cost_unit'], 'estimated_execution_work')
        self.assertEqual(old, before)

    def test_strict_production_adapter_accepts_both_baseline_and_index_scores(self):
        production = {'model': 'execution-work-v2', 'unit': 'estimated_execution_work',
            'stage': 'execution_preparation', 'supported': True, 'work': 25}
        row = {'logical_plan_stage': 'execution_preparation', 'cardinality': 1, 'baseline_cardinality': 1,
            'execution_cost': production, 'baseline_execution_cost': {**production, 'work': 100}}
        self.assertEqual(score(row), 25)
        self.assertEqual(score(row, baseline=True), 100)
        row['execution_cost'] = {**production, 'supported': False}
        with self.assertRaises(ValueError):
            score(row)

    def test_actual_database_statistics_differences_are_explicit(self):
        cost = {'model': 'execution-work-v2', 'unit': 'estimated_execution_work',
            'stage': 'execution_preparation', 'supported': True, 'work': 37}
        measured = {'queries': {'runtime-q': {'model_query_id': 'q',
            'execution_cost': cost, 'logical_plan_stage': 'execution_preparation'}}}
        audit = runtime_cost_audit(self.problem(), ['a', 'b'], measured)
        self.assertFalse(audit['all_costs_equal'])
        self.assertEqual(audit['queries'][0]['delta'], '7')
        self.assertEqual(audit['queries'][0]['status'], 'different_statistics_or_plan')
        measured['queries']['runtime-q'].pop('execution_cost')
        audit = runtime_cost_audit(self.problem(), ['a', 'b'], measured)
        self.assertEqual(audit['unknown_cost_count'], 1)
        self.assertFalse(audit['runtime_costs_used_to_reselect'])

    def test_unused_indexes_cannot_invent_plan_order_benefits(self):
        exported = {'model': 'execution-work-v2', 'unit': 'estimated_execution_work',
            'stage': 'execution_preparation', 'supported': True, 'work': 50}
        row = {'id': 'q', 'logical_plan_stage': 'execution_preparation',
            'cardinality': 1, 'baseline_cardinality': 1, 'candidate_ids': [],
            'execution_cost': exported, 'baseline_execution_cost': {**exported, 'work': 100}}
        with self.assertRaisesRegex(ValueError, 'Unused indexes'):
            validate_catalog_score(row)
        row.update(candidate_ids=['a'], index_rewrite_search={'compared': True, 'original_work': 90})
        with self.assertRaisesRegex(ValueError, 'original_work'):
            validate_catalog_score(row)
        row['index_rewrite_search']['original_work'] = 100
        self.assertEqual(validate_catalog_score(row), (50, 100))


class MaterializationReuseTests(unittest.TestCase):
    snapshot = [['graph', 100, 200], ['index', 10, 201]]

    def fixture(self, root):
        source, old, new = root / 'source', root / 'old', root / 'new'
        builds = {'a': {'commands': ['FILL a() FROM (RETURN 1)']}}
        config = {'database': '/original/source', 'database_snapshot': [['data', 1, 2]]}
        save(source / 'experiment.json', config)
        save(source / 'metadata-reserve/results.json', {'configuration': {**config, 'engine_digest': 'old-engine'},
            'results': [{'status': 'passed', 'selected': ['a'], 'actual_storage_bytes': 10,
                         'configuration_path': str(old)}]})
        save(old / 'selected.json', {'selected': ['a'], 'engine_digest': 'old-engine', 'builds_sha256': digest(builds)})
        save(old / 'build-complete.json', {'selected': ['a'], 'storage_bytes': 10,
            'storage': {'a': {'value': 10, 'unit': 'bytes', 'allocated_file_growth_bytes': 8,
                             'metadata_allowance_bytes': 2, 'file_growth_bytes': {'index': 8}}},
            'database_snapshot': self.snapshot, 'build_wall_seconds': 5})
        return source, old, new, builds

    def clone(self, source, destination, expected):
        record = {'source': str(source), 'source_snapshot': expected, 'clone_snapshot': self.snapshot}
        save(destination.parent / 'clone-complete.json', record)
        return record

    def reuse(self, source, selected, new, budget, builds, engine, **kwargs):
        with patch('selection.hetionet_cost_choice_experiment.clone_checked', side_effect=self.clone), \
             patch('selection.hetionet_cost_choice_experiment.campaign.database_snapshot', return_value=self.snapshot):
            return reuse_materialization(source, selected, new, budget, builds, engine, **kwargs)

    def chain(self, root):
        source, original, middle, builds = self.fixture(root)
        self.reuse(source, ['a'], middle, 10, builds, 'v2-engine')
        prior = root / 'v2-campaign'
        save(prior / 'results.json', {'configuration': {'engine_digest': 'v2-engine',
            'database': '/original/source', 'database_snapshot': [['data', 1, 2]]},
            'results': [{'status': 'passed', 'selected': ['a'], 'actual_storage_bytes': 10,
                         'configuration_path': str(middle)}]})
        return source, original, middle, root / 'v3', prior, builds

    def test_reuse_preserves_physical_engine_and_never_reuses_timings(self):
        with tempfile.TemporaryDirectory() as directory:
            source, old, new, builds = self.fixture(Path(directory))
            database, result = self.reuse(source, ['a'], new, 10, builds, 'new-engine')
            self.assertEqual(database, new / 'database')
            self.assertTrue(result['materialization_reused'])
            self.assertEqual(result['build_wall_seconds'], 0)
            self.assertEqual(result['historical_build_wall_seconds'], 5)
            import json
            record = json.loads((new / 'reuse.json').read_text())
            self.assertEqual(record['source_materialization_engine_digest'], 'old-engine')
            self.assertEqual(record['measurement_engine_digest'], 'new-engine')
            self.assertFalse(record['timing_samples_reused'])
            self.assertEqual(record['source_database_snapshot_sha256'], digest([['data', 1, 2]]))
            self.assertEqual(record['source_experiment'], str(source / 'experiment.json'))
            self.assertEqual(record['source_campaign_results'], str(source / 'metadata-reserve/results.json'))
            self.assertIn(str(source / 'experiment.json'), record['source_json_sha256'])
            self.assertFalse((new / 'measurements').exists())

    def test_additional_completed_campaign_can_reuse_a_previously_cloned_build(self):
        with tempfile.TemporaryDirectory() as directory:
            source, original, middle, new, prior, builds = self.chain(Path(directory))
            _, result = self.reuse(source, ['a'], new, 10, builds, 'v3-engine', prior_roots=[prior])
            import json
            record = json.loads((new / 'reuse.json').read_text())
            self.assertEqual(record['source_materialization_engine_digest'], 'old-engine')
            self.assertEqual(record['source_measurement_engine_digest'], 'v2-engine')
            self.assertEqual(json.loads((new / 'selected.json').read_text())['engine_digest'], 'v3-engine')
            self.assertEqual(result['historical_build_wall_seconds'], 5)
            self.assertIn(str(original / 'selected.json'), record['source_json_sha256'])
            self.assertIn(str(middle / 'clone-complete.json'), record['source_json_sha256'])

    def test_changed_definition_or_over_budget_cannot_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            source, old, new, builds = self.fixture(Path(directory))
            with patch('selection.hetionet_cost_choice_experiment.clone_checked') as clone:
                self.assertIsNone(reuse_materialization(source, ['a'], new, 9, builds, 'new-engine'))
                with self.assertRaisesRegex(ValueError, 'definitions'):
                    reuse_materialization(source, ['a'], new, 10, {'a': {'commands': ['different']}}, 'new-engine')
                clone.assert_not_called()

    def test_legacy_incomplete_reuse_chain_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            source, old, new, builds = self.fixture(Path(directory))
            import json
            deployment = json.loads((old / 'build-complete.json').read_text())
            save(old / 'build-complete.json', {**deployment, 'materialization_reused': True,
                                              'build_wall_seconds': 0})
            save(old / 'reuse.json', {'selected': ['a'], 'measurement_engine_digest': 'old-engine',
                'source_materialization_engine_digest': 'claimed-builder', 'builds_sha256': digest(builds),
                'actual_storage_bytes': 10, 'timing_samples_reused': False,
                'source_database': '/original/source', 'source_database_snapshot_sha256': digest([['data', 1, 2]])})
            with patch('selection.hetionet_cost_choice_experiment.clone_checked') as clone:
                with self.assertRaisesRegex(ValueError, 'Incomplete materialization ancestry'):
                    reuse_materialization(source, ['a'], new, 10, builds, 'new-engine')
                clone.assert_not_called()

    def test_conflicting_reuse_provenance_cannot_be_hidden_by_selected_record(self):
        for field, value in (('selected', ['other']), ('measurement_engine_digest', 'other-engine'),
                             ('builds_sha256', 'changed'), ('source_materialization_engine_digest', 'claimed-builder')):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                source, original, middle, new, prior, builds = self.chain(Path(directory))
                import json
                reused = json.loads((middle / 'reuse.json').read_text())
                save(middle / 'reuse.json', {**reused, field: value})
                with patch('selection.hetionet_cost_choice_experiment.clone_checked') as clone:
                    with self.assertRaises(ValueError):
                        reuse_materialization(source, ['a'], new, 10, builds, 'v3-engine', prior_roots=[prior])
                    clone.assert_not_called()

    def test_changed_or_missing_source_identity_cannot_reuse(self):
        for config in ({'database': '/different/source', 'database_snapshot': [['data', 1, 2]]},
                       {'database': '/original/source', 'database_snapshot': [['data', 2, 3]]},
                       {'database': '/original/source'},
                       {'database': '/original/source', 'database_snapshot': []}):
            with self.subTest(config=config), tempfile.TemporaryDirectory() as directory:
                source, old, new, builds = self.fixture(Path(directory))
                save(source / 'experiment.json', config)
                with patch('selection.hetionet_cost_choice_experiment.clone_checked') as clone:
                    with self.assertRaisesRegex(ValueError, 'source database snapshot'):
                        reuse_materialization(source, ['a'], new, 10, builds, 'new-engine')
                    clone.assert_not_called()

    def test_quarantined_catalog_is_rejected_even_with_completed_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            source, old, new, builds = self.fixture(Path(directory))
            save(old / 'DO_NOT_REUSE_OR_MEASURE.json', {'status': 'interrupted'})
            with patch('selection.hetionet_cost_choice_experiment.clone_checked') as clone:
                with self.assertRaisesRegex(ValueError, 'quarantined'):
                    reuse_materialization(source, ['a'], new, 10, builds, 'new-engine')
                clone.assert_not_called()

    def test_source_changed_during_clone_never_publishes_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            source, old, new, builds = self.fixture(Path(directory))
            def change_source(*args):
                save(source / 'experiment.json', {'database': '/changed'})
            with patch('selection.hetionet_cost_choice_experiment.clone_checked', side_effect=change_source):
                with self.assertRaisesRegex(ValueError, 'evidence changed'):
                    reuse_materialization(source, ['a'], new, 10, builds, 'new-engine')
            self.assertFalse((new / 'build-complete.json').exists())
            self.assertFalse((new / 'reuse.json').exists())

    def test_changed_ancestor_is_rejected_before_clone(self):
        with tempfile.TemporaryDirectory() as directory:
            source, original, middle, new, prior, builds = self.chain(Path(directory))
            save(original / 'selected.json', {'selected': ['a'], 'engine_digest': 'replaced'})
            with patch('selection.hetionet_cost_choice_experiment.clone_checked') as clone:
                with self.assertRaisesRegex(ValueError, 'evidence changed'):
                    reuse_materialization(source, ['a'], new, 10, builds, 'v3-engine', prior_roots=[prior])
                clone.assert_not_called()

    def test_any_ancestor_changed_during_clone_blocks_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            source, original, middle, new, prior, builds = self.chain(Path(directory))
            def change_ancestor(*args):
                save(original / 'selected.json', {'selected': ['a'], 'engine_digest': 'replaced'})
            with patch('selection.hetionet_cost_choice_experiment.clone_checked', side_effect=change_ancestor):
                with self.assertRaisesRegex(ValueError, 'evidence changed'):
                    reuse_materialization(source, ['a'], new, 10, builds, 'v3-engine', prior_roots=[prior])
            self.assertFalse((new / 'reuse.json').exists())
            self.assertFalse((new / 'build-complete.json').exists())

    def test_passed_campaign_row_must_match_actual_deployment_storage(self):
        with tempfile.TemporaryDirectory() as directory:
            source, old, new, builds = self.fixture(Path(directory))
            import json
            path = source / 'metadata-reserve/results.json'
            previous = json.loads(path.read_text())
            previous['results'][0]['actual_storage_bytes'] = 9
            save(path, previous)
            with patch('selection.hetionet_cost_choice_experiment.clone_checked') as clone:
                with self.assertRaisesRegex(ValueError, 'passed source campaign row'):
                    reuse_materialization(source, ['a'], new, 10, builds, 'new-engine')
                clone.assert_not_called()

    def test_ancestor_quarantined_during_clone_blocks_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            source, original, middle, new, prior, builds = self.chain(Path(directory))
            def quarantine_ancestor(*args):
                save(original / 'DO_NOT_REUSE_OR_MEASURE.json', {'status': 'interrupted'})
            with patch('selection.hetionet_cost_choice_experiment.clone_checked', side_effect=quarantine_ancestor):
                with self.assertRaisesRegex(ValueError, 'quarantined'):
                    reuse_materialization(source, ['a'], new, 10, builds, 'v3-engine', prior_roots=[prior])
            self.assertFalse((new / 'reuse.json').exists())
            self.assertFalse((new / 'build-complete.json').exists())


if __name__ == '__main__':
    unittest.main()
