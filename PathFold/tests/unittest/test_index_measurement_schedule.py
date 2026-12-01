"""Automatic exploration must preserve whole plans and honest missing data."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from myscripts.index_measurement_schedule import main, schedule_measurements


def fixture(rows, dependencies=None):
    prepared = {'pending_plans': [], 'jobs': [], 'job_records': {}, 'queries': {}}
    candidates = {}
    for pid, qid, required in rows:
        jid = 'job-' + pid
        for cid in required:
            candidates[cid] = {'id': cid, 'definition_key': 'definition:' + cid,
                               'requires': (dependencies or {}).get(cid, [])}
        prepared['pending_plans'].append({'id': pid, 'query_id': qid, 'requires': required,
            'explicit_views': required, 'semantic_check': 'passed', 'cost_scope': 'whole_query',
            'evidence': {'components': [{'owner': qid, 'job_id': jid}]}})
        prepared['jobs'].append({'id': jid, 'cypher': 'RETURN ' + repr(pid)})
        prepared['job_records'][jid] = {'owner': qid}
        prepared['queries'][qid] = {'complete': False, 'generation_complete': True,
                                   'truncated': False, 'truncation_reasons': [], 'counts': {}}
    for cid in dependencies or {}:
        candidates.setdefault(cid, {'id': cid, 'definition_key': 'definition:' + cid,
                                    'requires': dependencies[cid]})
    return prepared, candidates


class MeasurementScheduleTests(unittest.TestCase):
    def test_high_exposure_queries_get_first_turn_but_cannot_starve_others(self):
        prepared, candidates = fixture([('hot-a', 'hot', ['a']), ('hot-b', 'hot', ['b']),
                                         ('cold-c', 'cold', ['c'])])
        result = schedule_measurements(prepared, candidates, dict(a=2, b=1, c=3),
                                       dict(hot=100, cold=1), max_plans=2)
        self.assertTrue(result['selected_plan_ids'][0].startswith('hot-'))
        self.assertEqual(result['selected_plan_ids'][1], 'cold-c')
        self.assertEqual(result['query_selected_plans'], {'cold': 1, 'hot': 1})

    def test_old_zero_byte_plans_cannot_exhaust_the_exploration_budget(self):
        rows = [(f'old-{i}', 'high', ['old']) for i in range(30)] + [('new', 'low', ['new'])]
        prepared, candidates = fixture(rows)
        result = schedule_measurements(prepared, candidates, {'new': 10}, {'high': 100, 'low': 1},
            measured_candidates=['old'], max_new_candidates=1, max_new_storage_bytes=10, max_plans=1)
        self.assertEqual(result['selected_plan_ids'], ['new'])
        self.assertEqual(result['new_candidate_ids'], ['new'])
        self.assertEqual(result['estimated_new_storage_bytes'], 10)

    def test_dependencies_are_closed_shared_and_charged_once(self):
        prepared, candidates = fixture([('a', 'one', ['a']), ('b', 'two', ['b'])],
                                        {'a': ['dep'], 'b': ['dep'], 'dep': []})
        result = schedule_measurements(prepared, candidates, {'a': 2, 'b': 3, 'dep': 5},
            {'one': 2, 'two': 1}, max_new_candidates=3, max_new_storage_bytes=10, max_plans=2)
        self.assertEqual(result['candidate_ids'], ['a', 'b', 'dep'])
        self.assertEqual(result['estimated_new_storage_bytes'], 10)
        for plan in result['prepared']['pending_plans']:
            self.assertIn('dep', plan['requires'])
            self.assertEqual(plan['dependency_ids'], ['dep'])

    def test_a_joint_plan_is_never_scheduled_as_an_affordable_partial_subset(self):
        prepared, candidates = fixture([('joint', 'q', ['a', 'b'])])
        result = schedule_measurements(prepared, candidates, {'a': 4, 'b': 5}, {'q': 1},
            max_new_candidates=1, max_new_storage_bytes=8)
        self.assertEqual(result['candidate_ids'], [])
        self.assertEqual(result['prepared']['pending_plans'], [])
        self.assertEqual(result['omitted_plans'][0]['requires'], ['a', 'b'])
        self.assertEqual(set(result['omitted_plans'][0]['reasons']),
                         {'max_new_candidates', 'max_new_storage_bytes'})

    def test_unknown_new_space_is_not_zero_and_known_old_space_is_not_required(self):
        prepared, candidates = fixture([('unknown', 'q', ['unknown']), ('joint', 'q', ['old', 'new'])])
        result = schedule_measurements(prepared, candidates, {'new': {'estimated_bytes': 7}}, {'q': 1},
            measured_candidates=['old'], max_new_candidates=1, max_new_storage_bytes=7)
        self.assertEqual(result['candidate_ids'], ['new', 'old'])
        self.assertEqual(result['estimated_new_storage_bytes'], 7)
        self.assertIsNone(result['estimated_selected_storage_bytes'])
        self.assertEqual(result['unknown_selected_storage_candidates'], ['old'])
        omitted = next(p for p in result['omitted_plans'] if p['id'] == 'unknown')
        self.assertIn('new_candidate_storage_unknown', omitted['reasons'])

    def test_no_gain_labels_are_needed_to_explore_complementary_bundles(self):
        prepared, candidates = fixture([('single-' + c, 'q', [c]) for c in 'abc']
                                        + [('joint', 'q', ['d', 'e'])])
        for plan in prepared['pending_plans']:
            plan['estimated_saving'] = 0  # Deliberately ignored; not a pruning signal.
        result = schedule_measurements(prepared, candidates, {cid: 1 for cid in candidates}, {'q': 1},
            max_new_candidates=5, max_new_storage_bytes=5, max_plans=2)
        self.assertIn('joint', result['selected_plan_ids'])
        self.assertEqual(len(result['prepared']['pending_plans']), 2)

    def test_different_combinations_precede_more_variants_of_the_same_objects(self):
        prepared, candidates = fixture([(f'a-{i}', 'q', ['a']) for i in range(20)] + [('b', 'q', ['b'])])
        result = schedule_measurements(prepared, candidates, {'a': 1, 'b': 2}, {'q': 1},
            measured_candidates=['a', 'b'], max_new_candidates=0, max_plans=2)
        self.assertEqual({tuple(p['requires']) for p in result['prepared']['pending_plans']}, {('a',), ('b',)})

    def test_measured_plan_ids_do_not_suppress_unmeasured_combinations(self):
        prepared, candidates = fixture([('old-a', 'q', ['a']), ('old-b', 'q', ['b']), ('new-ab', 'q', ['a', 'b'])])
        result = schedule_measurements(prepared, candidates, {}, {'q': 1}, measured_candidates=['a', 'b'],
            measured_plan_ids=['old-a', 'old-b'], max_new_candidates=0, max_new_storage_bytes=0)
        self.assertEqual(result['selected_plan_ids'], ['new-ab'])
        self.assertEqual(result['estimated_new_storage_bytes'], 0)
        self.assertEqual(len(result['omitted_plans']), 2)

    def test_zero_budget_is_reported_without_mutating_the_proposals(self):
        prepared, candidates = fixture([('a', 'q', ['a'])])
        original = copy.deepcopy(prepared)
        result = schedule_measurements(prepared, candidates, {'a': 1}, {'q': 1}, max_plans=0)
        self.assertEqual(prepared, original)
        self.assertEqual(result['candidate_ids'], [])
        self.assertEqual(result['prepared']['jobs'], [])
        self.assertTrue(result['prepared']['queries']['q']['truncated'])
        self.assertFalse(result['prepared']['queries']['q']['generation_complete'])
        self.assertEqual(result['omitted_plans'][0]['reasons'], ['max_plans'])

    def test_diagnostic_and_unknown_exposure_plans_are_explicitly_excluded(self):
        prepared, candidates = fixture([('diag', 'q', ['a']), ('unknown', 'other', ['b'])])
        prepared['pending_plans'][0]['cost_scope'] = 'unknown_until_complete_physical_request_measurement'
        result = schedule_measurements(prepared, candidates, {'a': 1, 'b': 1}, {'q': 1})
        self.assertEqual(result['selected_plan_ids'], [])
        reasons = {row['id']: row['reasons'][0] for row in result['omitted_plans']}
        self.assertEqual(reasons['diag'], 'not_a_supported_complete_plan')
        self.assertEqual(reasons['unknown'], 'query_exposure_unknown')

    def test_dependency_cycles_and_missing_query_text_do_not_become_partial_plans(self):
        prepared, candidates = fixture([('cycle', 'q', ['a']), ('text', 'q', ['c'])],
                                        {'a': ['b'], 'b': ['a']})
        prepared['jobs'] = [job for job in prepared['jobs'] if job['id'] != 'job-text']
        result = schedule_measurements(prepared, candidates, {cid: 1 for cid in candidates}, {'q': 1})
        self.assertEqual(result['candidate_ids'], [])
        self.assertIn('candidate_dependency_cycle', result['omitted_plans'][0]['reasons'][0])
        self.assertEqual(result['omitted_plans'][1]['reasons'], ['missing_complete_query_text'])

    def test_order_and_candidate_names_do_not_encode_a_reference_solution(self):
        prepared, candidates = fixture([('p1', 'q', ['a']), ('p2', 'q', ['b']), ('p3', 'q', ['a', 'b'])])
        original = schedule_measurements(prepared, candidates, {'a': 2, 'b': 1}, {'q': 1}, max_plans=2)
        rename = {'a': 'manual-looking', 'b': 'unrelated-benchmark'}
        changed = copy.deepcopy(prepared)
        changed['pending_plans'].reverse()
        changed['jobs'].reverse()
        for plan in changed['pending_plans']:
            for field in ('requires', 'explicit_views'):
                plan[field] = [rename[cid] for cid in plan[field]]
        renamed = {rename[cid]: dict(row, id=rename[cid]) for cid, row in candidates.items()}
        result = schedule_measurements(changed, renamed, {rename['a']: 2, rename['b']: 1}, {'q': 1}, max_plans=2)
        self.assertEqual(original['selected_plan_ids'], result['selected_plan_ids'])
        self.assertEqual({rename[cid] for cid in original['candidate_ids']}, set(result['candidate_ids']))

    def test_invalid_numbers_and_budgets_fail_instead_of_becoming_zero(self):
        prepared, candidates = fixture([('a', 'q', ['a'])])
        for value in (-1, True, 'NaN', 'Infinity'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                schedule_measurements(prepared, candidates, {'a': value}, {'q': 1})
        with self.assertRaises(ValueError):
            schedule_measurements(prepared, candidates, {'a': 1}, {'q': 1}, max_new_candidates=-1)

    def test_cli_emits_a_self_contained_filtered_prepared_job(self):
        prepared, candidates = fixture([('a', 'q', ['a'])])
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            inputs = {'prepared': prepared, 'candidates': candidates, 'storage-estimates': {'a': 3},
                      'query-exposure': {'q': '5/2'}}
            args = []
            for name, data in inputs.items():
                path = folder / (name + '.json')
                path.write_text(json.dumps(data))
                args += ['--' + name, str(path)]
            output = folder / 'result.json'
            main(args + ['--output', str(output), '--max-new-candidates', '1', '--max-new-storage-bytes', '3'])
            result = json.loads(output.read_text())
            self.assertEqual(result['candidate_ids'], ['a'])
            self.assertEqual(result['prepared']['jobs'], prepared['jobs'])
            self.assertEqual(result['query_exposure']['q'], '5/2')


if __name__ == '__main__':
    unittest.main()
