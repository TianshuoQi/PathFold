import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from selection.estimate import priced_problem
from selection.indexed import estimate, resume_probe, read
from selection.select import save
from selection.tests.test_coverage_provenance import fixture


class HistoryCostReuseTests(unittest.TestCase):
    def setup_runs(self, directory):
        source, target = Path(directory) / 'source', Path(directory) / 'target'
        enumeration, prepared, storage, costs = fixture()
        enumeration['input']['queries'][0]['parameter_types'] = {}
        enumeration['input']['queries'].append({'id': 'r', 'cypher': 'RETURN 2',
            'parameter_types': {}, 'executions': [{'count': 1}]})
        costs['baseline:r'] = {'work': 40}
        for root in (source, target):
            save(root / 'catalog/schema.yaml', {'fixture': 'schema'})
            save(root / 'catalog/statistics.json', {'fixture': 'statistics'})
            save(root / 'plans/native-builds.json', {'fixture': 'builds'})
            save(root / 'plans/prepared.json', prepared)
            save(root / 'plans/budget-admission.json', {'budget_bytes': 10})
            save(root / 'catalog/completed.json', {'catalog_kind': 'hypothetical',
                'input_sha256': {}, 'storage': storage, 'builds_sha256': 'builds'})
            save(root / 'plans/native-enumeration.json', enumeration)
        save(source / 'estimated/costs.json', costs)
        save(source / 'estimated/problem.json', priced_problem(enumeration, prepared, storage, costs,
            provenance={'statistics_sha256': 'statistics'}))
        changed = copy.deepcopy(enumeration)
        changed['input']['queries'][1]['executions'][0]['count'] = 9
        save(target / 'plans/native-enumeration.json', changed)
        return source, target, prepared

    def run_reuse(self, source, target):
        guard = Mock(digest='engine')
        with patch('selection.indexed.config', return_value={'probe': 'planner',
                'probe_digest': 'engine', 'engine_digest': 'engine'}), \
             patch('selection.indexed.EngineGuard', return_value=guard), \
             patch('selection.indexed.probe', side_effect=AssertionError('No new planner run')):
            return estimate(target, reuse_from=source)

    def test_history_changes_frequency_but_reuses_identical_query_costs(self):
        import json
        with tempfile.TemporaryDirectory() as directory:
            source, target, _ = self.setup_runs(directory)
            self.assertEqual(self.run_reuse(source, target)['status'], 'estimated')
            problem = json.loads((target / 'estimated/problem.json').read_text())
            self.assertEqual([q['frequency'] for q in problem['queries']], ['1/10', '9/10'])
            self.assertEqual([q['baseline_cost'] for q in problem['queries']], [10, 40])
            self.assertFalse(problem['model_provenance']['reused_estimates']['uses_runtime_timings'])

    def test_changed_plan_or_catalog_cannot_reuse_estimates(self):
        for change in ('plan', 'catalog'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                source, target, prepared = self.setup_runs(directory)
                if change == 'plan':
                    prepared['jobs'][0]['cypher'] = 'RETURN 99'
                    save(target / 'plans/prepared.json', prepared)
                else:
                    save(target / 'catalog/schema.yaml', {'fixture': 'different'})
                with self.assertRaisesRegex(ValueError, 'identical engine'):
                    self.run_reuse(source, target)


class MetadataResumeTests(unittest.TestCase):
    def fixture(self, folder):
        request = {'schema': 'schema', 'queries': [{'id': str(i)} for i in range(5)]}
        raw = {'complete': False, 'schema_yaml': 'schema', 'statistics': {'n': 1},
               'cost_unit': 'units', 'queries': [{'id': '0', 'ok': True}]}
        save(folder / 'metadata-input.json', request)
        save(folder / 'metadata-output.json', raw)
        return request, raw

    def test_resume_only_missing_jobs_and_preserves_checkpoint_after_each_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            request, raw = self.fixture(folder)
            calls = []
            def run(engine, chunk, target, **kwargs):
                calls.append([q['id'] for q in chunk['queries']])
                return {**raw, 'complete': True,
                        'queries': [{**q, 'ok': True} for q in chunk['queries']]}
            with patch('selection.indexed.probe', side_effect=run):
                result = resume_probe('engine', request, folder, batch_size=2)
            self.assertEqual(sorted(calls), [['1', '2'], ['3', '4']])
            self.assertTrue(result['complete'])
            self.assertEqual([q['id'] for q in result['queries']], list('01234'))
            self.assertEqual(read(folder / 'metadata-output.json'), result)
            with patch('selection.indexed.probe', side_effect=AssertionError('No repeated work')):
                self.assertEqual(resume_probe('engine', request, folder), result)

    def test_resume_rejects_changed_request_checkpoint_or_statistics(self):
        for change in ('request', 'checkpoint', 'statistics', 'recorded_failure'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                request, raw = self.fixture(folder)
                if change == 'request':
                    request['queries'][0]['cypher'] = 'different'
                elif change == 'checkpoint':
                    raw['queries'][0]['id'] = '4'
                    save(folder / 'metadata-output.json', raw)
                elif change == 'recorded_failure':
                    save(folder / 'metadata-resume-1-input.json', {**request, 'queries': request['queries'][1:]})
                    save(folder / 'metadata-resume-1-output.json', {**raw,
                        'queries': [{'id': '1', 'ok': False, 'error': 'unsupported query'}]})
                def run(engine, chunk, target, **kwargs):
                    return {**raw, 'complete': True, 'statistics': {'n': 2},
                            'queries': [{**q, 'ok': True} for q in chunk['queries']]}
                with patch('selection.indexed.probe', side_effect=run) as planner, self.assertRaises(ValueError):
                    resume_probe('engine', request, folder)
                if change != 'statistics':
                    planner.assert_not_called()


if __name__ == '__main__':
    unittest.main()
