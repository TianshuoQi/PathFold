"""A role projection keeps the finite supplied-plan objective and evidence."""
import copy
from fractions import Fraction
import unittest

from selection.complete_plan_admission import VERSION, admit_complete_plan_candidates
from selection.coverage import candidate_coverage, summarize_coverage
from selection.optimizer import evaluate
from selection.ranked_baselines import select_frequency, select_single_gain_density


def fixture():
    candidates = [dict(id='a', definition_key='def-a', requires=['helper'], resources={'labels': 1}),
                  dict(id='b', definition_key='def-b', resources={'labels': 2}),
                  dict(id='helper', definition_key='def-helper', resources={'labels': 1}),
                  dict(id='orphan', definition_key='def-orphan', requires=['orphan-helper'],
                       resources={'labels': 1}),
                  dict(id='orphan-helper', definition_key='def-orphan-helper', resources={'labels': 0})]
    queries = [dict(id='q', cypher='RETURN 1', executions=[dict(count=3)],
                    computation_source_query_ids=['source']),
               dict(id='idle', cypher='RETURN 2', executions=[dict(count=7)]),
               dict(id='source', cypher='RETURN 3', role='computation_source')]
    native = dict(candidates=candidates, input=dict(queries=queries),
        uses=[dict(candidate_ids=['a'], source='q/0/0'),
              dict(candidate_ids=['b'], source='q/0/1'),
              dict(candidate_ids=['orphan'], source='source/0/0'),
              dict(candidate_ids=['a', 'orphan'], source='q/0/2')],
        query_parts=[dict(source='q/0/0', evidence='original-boundaries')],
        candidate_workload=[dict(definition_key=row['definition_key'], query_ids=['q']) for row in candidates],
        candidate_generation=dict(complete=False, truncated=True, scope='original finite grammar',
                                  reasons=[dict(reason='max_views')]),
        conflicts=[['a', 'b'], ['b', 'orphan']], resource_limits={'labels': 2})
    plans, jobs, records = [], [], {}
    for pid, cid, use_index in [('a-best', 'a', 0), ('a-dominated', 'a', 0), ('b-nonbeneficial', 'b', 1)]:
        job_id = 'job-' + pid
        jobs.append(dict(id=job_id, cypher='RETURN 1'))
        records[job_id] = dict(owner='q', requires=[cid])
        plans.append(dict(id=pid, query_id='q', requires=[cid], explicit_views=[cid],
            semantic_check='passed', cost_scope='whole_query',
            evidence=dict(components=[dict(job_id=job_id, owner='q')], use_indices=[use_index])))
    prepared = dict(pending_plans=plans, jobs=jobs, job_records=records, planning_only=True,
        queries={'q': dict(generation_complete=False, truncated=True,
                           unsupported=[dict(reason='current grammar cannot compose this use')]),
                 'idle': dict(generation_complete=True, truncated=False)},
        missing_baselines={'q': ['q'], 'idle': ['idle']},
        diagnostic_jobs=[dict(id='diagnostic-only', cypher='RETURN 4')],
        unpriced_pipeline_proposals=[dict(query_id='q', requires=['orphan'])])
    sizes = {'a': 4, 'b': 3, 'helper': 1, 'orphan': 2, 'orphan-helper': 1}
    storage = dict(storage={cid: dict(unit='bytes', value=value, evidence='estimated')
                            for cid, value in sizes.items()},
                   catalog_kind='hypothetical', physical_builds=0, builds_sha256='full-catalogue-sha')
    return native, prepared, storage


def priced(native, prepared, storage):
    costs = {'a-best': 20, 'a-dominated': 95, 'b-nonbeneficial': 120}
    return dict(mode='plans', budget_bytes=7, conflicts=copy.deepcopy(native['conflicts']),
        resource_limits=copy.deepcopy(native['resource_limits']), cost_coverage=dict(complete=True),
        candidates=[dict(id=row['id'], requires=row.get('requires', []), resources=row['resources'],
                         size_bytes=storage['storage'][row['id']]['value'],
                         build_cost=0, maintenance_cost=0) for row in native['candidates']],
        queries=[dict(id='q', frequency=3, baseline_cost=100,
            plans=[dict(id=plan['id'], requires=plan['requires'], explicit_views=plan['explicit_views'],
                        cost_scope=plan['cost_scope'], cost=costs[plan['id']]) for plan in prepared['pending_plans']]),
            dict(id='idle', frequency=7, baseline_cost=10, plans=[])])


class CompletePlanAdmissionTests(unittest.TestCase):
    def test_dependency_closure_includes_helper_and_every_supplied_plan_role(self):
        native, prepared, storage = fixture()
        selection, prices, report = admit_complete_plan_candidates(native, prepared, storage)
        self.assertEqual(report['version'], VERSION)
        self.assertEqual(report['retained_ids'], ['a', 'b', 'helper'])
        self.assertEqual(set(report['excluded']), {'orphan', 'orphan-helper'})
        roles = report['evidence']['prepared_plan_indices']
        self.assertEqual(roles['helper'], {'legitimate_build_prerequisite': [0, 1]})
        self.assertEqual(roles['a']['explicit_read'], [0, 1])
        self.assertEqual(roles['b']['explicit_read'], [2])
        self.assertEqual(selection['conflicts'], [['a', 'b']])
        self.assertEqual(selection['resource_limits'], native['resource_limits'])
        self.assertEqual([row['definition_key'] for row in selection['candidate_workload']],
                         ['def-a', 'def-b', 'def-helper'])
        self.assertEqual(prices['builds_sha256'], storage['builds_sha256'])

    def test_inputs_queries_original_uses_indices_and_jobs_are_not_mutated(self):
        inputs = fixture()
        before = copy.deepcopy(inputs)
        selection, prices, report = admit_complete_plan_candidates(*inputs)
        self.assertEqual(inputs, before)
        self.assertEqual(selection['input'], inputs[0]['input'])
        self.assertEqual(selection['uses'], inputs[0]['uses'])
        self.assertEqual(selection['query_parts'], inputs[0]['query_parts'])
        self.assertEqual(report['queries_without_alternative_plans'], ['idle'])
        self.assertEqual(report['workload_query_count'], 2)
        self.assertEqual(report['prepared_plan_count'], 3)
        self.assertIn('never reuse', selection['complete_plan_admission']['input_role'])
        selection['uses'][0]['candidate_ids'].append('changed')
        prices['storage']['a']['value'] = 999
        self.assertEqual(inputs, before)

    def test_no_price_or_dominance_decision_and_no_global_zero_benefit_claim(self):
        native, prepared, storage = fixture()
        _, _, report = admit_complete_plan_candidates(native, prepared, storage)
        changed = copy.deepcopy(storage)
        for row in changed['storage'].values():
            row['value'] = 'unknown-price-not-read-by-this-stage'
        changed_prepared = copy.deepcopy(prepared)
        for plan in changed_prepared['pending_plans']:
            plan['cost'] = 10 ** 80
        _, projected, other = admit_complete_plan_candidates(native, changed_prepared, changed)
        self.assertEqual(report['retained_ids'], other['retained_ids'])
        self.assertEqual(other['plans_with_upstream_cost_field'], 3)
        self.assertFalse(report['uses_prices_for_eligibility'])
        self.assertFalse(report['global_zero_benefit_claimed'])
        self.assertTrue(report['independent_pricing_required'])
        self.assertEqual(projected['storage']['a']['value'], 'unknown-price-not-read-by-this-stage')
        orphan = report['excluded']['orphan']
        self.assertEqual(orphan['reason'], 'no_supplied_complete_plan_role')
        self.assertEqual(orphan['native_use_indices'], [2, 3])
        self.assertEqual(orphan['native_use_owners'], ['q', 'source'])
        self.assertEqual(orphan['online_consumer_query_ids'], ['q'])
        self.assertFalse(orphan['global_zero_benefit_claimed'])
        self.assertEqual(orphan['eligible_dependency_intersection'], [])
        self.assertEqual(orphan['activatable_prepared_plan_count'], 0)
        self.assertIn('unsupported', orphan['generation_evidence']['q'])

    def test_repeated_reads_preserve_usage_multiplicity_and_original_indices(self):
        native, prepared, storage = fixture()
        native['uses'][0]['candidate_ids'] = ['a', 'a']
        native['uses'][2]['candidate_ids'] = ['orphan', 'orphan']
        prepared['pending_plans'][0]['read_use_count'] = 2
        selected, _, report = admit_complete_plan_candidates(native, prepared, storage)
        self.assertEqual(selected['uses'][0]['candidate_ids'], ['a', 'a'])
        self.assertEqual(selected['uses'][2]['candidate_ids'], ['orphan', 'orphan'])
        self.assertEqual(report['retained_ids'], ['a', 'b', 'helper'])
        self.assertEqual(report['excluded']['orphan']['native_use_indices'], [2, 3])
        self.assertEqual(prepared['pending_plans'][0]['read_use_count'], 2)

    def test_generation_coverage_and_report_identity_survive_normalization(self):
        native, prepared, storage = fixture()
        selection, _, report = admit_complete_plan_candidates(native, prepared, storage)
        coverage = summarize_coverage(selection, prepared)
        generation = selection['candidate_generation']
        self.assertFalse(generation['complete'])
        self.assertTrue(generation['truncated'])
        self.assertIn(dict(reason='max_views'), generation['reasons'])
        scope = generation['complete_plan_admission']
        self.assertEqual((scope['input_candidates'], scope['retained_candidates'], scope['excluded_candidates']),
                         (5, 3, 2))
        self.assertEqual(scope, selection['complete_plan_admission'])
        self.assertEqual(len(scope['report_sha256']), 64)
        self.assertFalse(coverage['coverage_summary']['global_rewrite_coverage_proven'])
        changed = copy.deepcopy(native)
        changed['uses'][2]['source'] = 'q/0/7'
        changed_selection, _, changed_report = admit_complete_plan_candidates(changed, prepared, storage)
        self.assertNotEqual(report['input_sha256']['native'], changed_report['input_sha256']['native'])
        self.assertNotEqual(scope['report_sha256'], changed_selection['complete_plan_admission']['report_sha256'])

    def test_missing_duplicate_or_cyclic_dependency_cannot_hide_in_excluded_pool(self):
        for mutation in (lambda n: n['candidates'][-1].update(requires=['missing']),
                         lambda n: n['candidates'][-1].update(requires=['orphan']),
                         lambda n: n['candidates'][0].update(requires=['helper', 'helper']),
                         lambda n: n['candidates'].append(copy.deepcopy(n['candidates'][0]))):
            native, prepared, storage = fixture()
            mutation(native)
            with self.assertRaises(ValueError):
                admit_complete_plan_candidates(native, prepared, storage)

    def test_dangling_use_conflict_workload_or_storage_fails_closed(self):
        mutations = [lambda n, p, s: n['uses'][2].update(candidate_ids=['unknown']),
                     lambda n, p, s: n['conflicts'].append(['a', 'unknown']),
                     lambda n, p, s: n['candidate_workload'][0].update(definition_key='unknown'),
                     lambda n, p, s: s['storage'].pop('orphan'),
                     lambda n, p, s: s['storage'].update(extra=dict(value=1)),
                     lambda n, p, s: p['queries'].pop('idle'),
                     lambda n, p, s: n['input']['queries'].append(copy.deepcopy(n['input']['queries'][0]))]
        for mutation in mutations:
            inputs = fixture()
            mutation(*inputs)
            with self.assertRaises(ValueError):
                admit_complete_plan_candidates(*inputs)

    def test_partial_unbound_or_tampered_plan_is_an_error_not_an_exclusion(self):
        mutations = [lambda n, p, s: p['pending_plans'][0].update(cost_scope='fragment'),
                     lambda n, p, s: p['pending_plans'][0].update(semantic_check='unknown'),
                     lambda n, p, s: p['pending_plans'][0].update(query_id='source'),
                     lambda n, p, s: p['pending_plans'].append(copy.deepcopy(p['pending_plans'][0])),
                     lambda n, p, s: p['pending_plans'][0].update(explicit_views=['orphan']),
                     lambda n, p, s: p['pending_plans'][0].update(requires=['unknown'], explicit_views=[]),
                     lambda n, p, s: p['jobs'].pop(0),
                     lambda n, p, s: p['jobs'].append(copy.deepcopy(p['jobs'][0])),
                     lambda n, p, s: p['pending_plans'][0]['evidence'].update(use_indices=[99]),
                     lambda n, p, s: p['pending_plans'][0]['evidence'].update(use_indices=[True]),
                     lambda n, p, s: p['pending_plans'][0]['evidence'].update(use_indices=[3]),
                     lambda n, p, s: p['pending_plans'][0]['evidence']['components'][0].update(owner='idle'),
                     lambda n, p, s: p['job_records']['job-a-best'].update(requires=['orphan']),
                     lambda n, p, s: p['pending_plans'][0].update(requires=[], explicit_views=[])]
        for mutation in mutations:
            inputs = fixture()
            mutation(*inputs)
            with self.assertRaises(ValueError):
                admit_complete_plan_candidates(*inputs)

    def test_false_complete_pipeline_without_original_set_contract_fails(self):
        native, prepared, storage = fixture()
        plan = prepared['pending_plans'][0]
        plan['cost_scope'] = 'whole_query_pipeline'
        plan['evidence']['components'].insert(0, dict(job_id='job-a-dominated', owner='source'))
        with self.assertRaisesRegex(ValueError, 'whole-query component'):
            admit_complete_plan_candidates(native, prepared, storage)

    def test_orphan_closure_that_activates_complementary_plan_cannot_be_silently_removed(self):
        native, prepared, storage = fixture()
        native['candidates'][3]['requires'] = ['a', 'b']
        plan = prepared['pending_plans'][0]
        plan.update(requires=['a', 'b'], explicit_views=['a', 'b'])
        plan['evidence']['use_indices'] = [0, 1]
        prepared['job_records']['job-a-best']['requires'] = ['a', 'b']
        prepared['pending_plans'] = [plan]
        full = priced(native, prepared, storage)
        full['conflicts'] = []
        full['budget_bytes'] = 20
        full['resource_limits']['labels'] = 10
        self.assertEqual(select_single_gain_density(full)['selected'], ['a', 'b', 'helper', 'orphan'])
        without_orphan = copy.deepcopy(full)
        without_orphan['candidates'] = [row for row in full['candidates'] if row['id'] != 'orphan']
        self.assertEqual(select_single_gain_density(without_orphan)['selected'], [])
        with self.assertRaisesRegex(ValueError, 'Unsupported combination seed: candidate orphan'):
            admit_complete_plan_candidates(native, prepared, storage)

    def test_unconditional_alternative_must_not_masquerade_as_complete_role_evidence(self):
        native, prepared, storage = fixture()
        prepared['pending_plans'][0].update(requires=[], explicit_views=[])
        prepared['pending_plans'][0]['evidence']['use_indices'] = []
        prepared['job_records']['job-a-best']['requires'] = []
        with self.assertRaisesRegex(ValueError, 'unconditional plans belong in the baseline'):
            admit_complete_plan_candidates(native, prepared, storage)

    def test_no_plans_and_unknown_prices_keep_every_query_and_empty_selectable_pool(self):
        native, prepared, storage = fixture()
        prepared['pending_plans'] = []
        projected, prices, report = admit_complete_plan_candidates(native, prepared, storage)
        self.assertEqual(projected['candidates'], [])
        self.assertEqual(prices['storage'], {})
        self.assertEqual(projected['input'], native['input'])
        self.assertEqual(projected['uses'], native['uses'])
        self.assertEqual(report['queries_without_alternative_plans'], ['idle', 'q'])
        self.assertEqual(len(report['excluded']), len(native['candidates']))
        self.assertTrue(report['independent_pricing_required'])

    def test_flat_storage_and_id_workload_annotations_are_projected_without_repricing(self):
        native, prepared, storage = fixture()
        native['candidate_workload'] = [dict(candidate_id=row['id']) for row in native['candidates']]
        projected, prices, _ = admit_complete_plan_candidates(native, prepared, storage['storage'])
        self.assertEqual(set(prices), {'a', 'b', 'helper'})
        self.assertEqual(projected['candidate_workload'],
                         [dict(candidate_id=cid) for cid in ('a', 'b', 'helper')])
        self.assertEqual(prices['a'], storage['storage']['a'])
        with self.assertRaisesRegex(ValueError, 'original native'):
            admit_complete_plan_candidates(projected, prepared, prices)

    def test_strict_coverage_still_requires_all_complete_costs_after_admission(self):
        native, prepared, storage = fixture()
        projected, prices, _ = admit_complete_plan_candidates(native, prepared, storage)
        full = priced(native, prepared, storage)
        selected = priced(projected, prepared, prices)
        self.assertEqual(candidate_coverage(full, native)['status'], 'candidate_universe_unassessed')
        self.assertEqual(candidate_coverage(selected, projected)['status'], 'passed_candidate_coverage_only')
        selected['queries'][0]['plans'][0].pop('cost')
        self.assertNotEqual(candidate_coverage(selected, projected)['status'], 'passed_candidate_coverage_only')
        selected = priced(projected, prepared, prices)
        selected['cost_coverage']['complete'] = False
        self.assertEqual(candidate_coverage(selected, projected)['status'], 'candidate_universe_unpriced_plans')

    def test_exhaustive_projection_keeps_finite_objective_under_dependencies_conflicts_resources(self):
        native, prepared, storage = fixture()
        projected, prices, report = admit_complete_plan_candidates(native, prepared, storage)
        full = priced(native, prepared, storage)
        selected = priced(projected, prepared, prices)
        eligible = set(report['retained_ids'])
        ids = [row['id'] for row in native['candidates']]
        for budget in range(12):
            for labels in range(4):
                full['budget_bytes'] = selected['budget_bytes'] = budget
                full['resource_limits']['labels'] = selected['resource_limits']['labels'] = labels
                before_best = after_best = Fraction(0)
                for mask in range(1 << len(ids)):
                    deployment = [cid for index, cid in enumerate(ids) if mask & (1 << index)]
                    before = evaluate(full, deployment)
                    if not before['feasible']:
                        continue
                    kept = [cid for cid in deployment if cid in eligible]
                    after = evaluate(selected, kept)
                    self.assertTrue(after['feasible'])
                    self.assertEqual(after['objective'], before['objective'])
                    self.assertEqual(after['query_plans'], before['query_plans'])
                    before_best = max(before_best, Fraction(before['objective']))
                    after_best = max(after_best, Fraction(after['objective']))
                self.assertEqual(before_best, after_best)

    def test_frequency_and_density_choices_do_not_change_when_zero_role_candidates_are_projected(self):
        native, prepared, storage = fixture()
        projected, prices, _ = admit_complete_plan_candidates(native, prepared, storage)
        full, selected = priced(native, prepared, storage), priced(projected, prepared, prices)
        for budget in (0, 1, 3, 4, 5, 7, 20):
            full['budget_bytes'] = selected['budget_bytes'] = budget
            for policy in (select_frequency, select_single_gain_density):
                before, after = policy(full), policy(selected)
                for key in ('selected', 'build_order', 'query_plans', 'objective', 'size_bytes',
                            'resource_usage', 'cost_breakdown'):
                    self.assertEqual(before[key], after[key], (policy.__name__, budget, key))
                for row in before['ranking']:
                    if row['id'] in ('orphan', 'orphan-helper'):
                        self.assertEqual(row['score'], '0')
                        self.assertEqual(row['reason'], 'nonpositive_score')
                # A nonbeneficial complete plan remains a real frequency owner.
                if policy is select_frequency:
                    self.assertEqual(next(row for row in after['ranking'] if row['id'] == 'b')['score'], '3')


if __name__ == '__main__':
    unittest.main()
