"""Pure metadata contracts: original SET is charged on every complete request."""
import copy
import hashlib
import unittest
import sys

from selection.engine_root import engine_available, engine_root
if not engine_available():
    raise unittest.SkipTest('needs the PathFold engine source (PATHFOLD_SOURCE)')
if str(engine_root()) not in sys.path:
    sys.path.append(str(engine_root()))  # engine tests/ only; myscripts stays this copy

from myscripts.estimate_joint_index_plans import prepare_joint_jobs, retained_online_components
from selection.generated_costs import complete_jobs, batch_costs, completed_preparation
from selection.estimate import priced_problem, ONLINE_UPDATE_COST_CONTRACT
from tests.unittest.test_joint_index_plan_estimation import enumeration_fixture, fixture_module


def fixture(*, two_requests=False, second_producer=False):
    enumeration = enumeration_fixture()
    query = enumeration['input']['queries'][0]
    commands = []
    for ordinal in range(2 if second_producer else 1):
        name, sid = f'weight-{ordinal}', f'producer-{ordinal}'
        cypher = f'MATCH (a:Person)-[e:KNOWS]->(b:Person) SET e.weight{ordinal} = {ordinal + 1}'
        command = dict(id=name, role='online_update_producer', cypher=cypher,
            sha256=hashlib.sha256(cypher.encode()).hexdigest(),
            writes=[dict(kind='edge', relationship_type='KNOWS', property=f'weight{ordinal}', type='DOUBLE')],
            depends_on=[] if ordinal == 0 else ['weight-0'], parameter_types={}, parameters={})
        commands.append(command)
        enumeration['input']['queries'].append(dict(id=sid, role='computation_source',
            computation_source_id=name, depends_on=[] if ordinal == 0 else ['producer-0'],
            cypher='MATCH ()-[e:KNOWS]->() RETURN COUNT(e)', executions=[],
            provenance=dict(declaration=dict(sha256=command['sha256']))))
    query['computation_source_query_ids'] = [f'producer-{len(commands)-1}']
    query['online_pipeline'] = dict(full_request_requires_online_updates=True,
        execution_order=commands + [dict(role='consumer', cypher=query['cypher'],
            sha256=hashlib.sha256(query['cypher'].encode()).hexdigest(), parameter_types={}, parameters={})])
    online = {'test': [dict(command, source_query_id=f'producer-{i}') for i, command in enumerate(commands)]}
    if two_requests:
        another = copy.deepcopy(query)
        another.update(id='another', executions=[dict(count=2)])
        enumeration['input']['queries'].append(another)
        online['another'] = copy.deepcopy(online['test'])
    _, _, accesses, candidates = fixture_module.count_fixture()
    for cid, candidate in candidates.items():
        candidate['definition_key'] = cid
    prepared = prepare_joint_jobs(enumeration, candidates, accesses, online_commands=online)
    storage = {candidate['id']: {'value': 1} for candidate in enumeration['candidates']}
    return enumeration, prepared, storage, online


FILLS = ['FILL I WITH MATCH (p:Person) RETURN p']


def priced_fixture(enumeration, prepared):
    queries, jobs = complete_jobs(enumeration, prepared)
    raw = dict(complete=True, executes_queries=False, uses_fill_rewriter=False,
        implicit_rewrite_disabled=True, executes_fills=False, catalog_fills=FILLS,
        registered_catalog_entries=['I'], queries=[])
    for job in jobs:
        update = job.get('allow_property_updates') is True
        value = 40 if update else 100 if job['id'].startswith('baseline:') else 25
        row = dict(id=job['id'], ok=True, logical_plan_stage='execution_preparation',
            execution_cost=dict(model='execution-work-v2', unit='estimated_execution_work',
                stage='execution_preparation', supported=True, work=value,
                operators=[dict(type='SET_PROPERTY', input_rows=4, output_rows=4, local_work=20)] if update else []),
            index_rewrite_search=dict(compared=False, alternatives=0, failures=0),
            wire_column_source='GResultSchema_alias_contract',
            wire_columns=[] if update else [dict(name='count', type='INT64')],
            has_property_updates=update, allow_property_updates=update)
        if update:
            row.update(property_update_cost_contract=ONLINE_UPDATE_COST_CONTRACT,
                       no_dependent_fill_maintenance=True)
        raw['queries'].append(row)
    costs = batch_costs(jobs, raw, fills=FILLS)
    return queries, jobs, raw, costs


class RetainedOnlineCostTests(unittest.TestCase):
    def test_original_set_is_an_independent_job_and_remains_pending_before_pricing(self):
        enumeration, prepared, _, _ = fixture()
        self.assertTrue(prepared['pending_plans'])
        self.assertIn('test', prepared['unpriced_pipeline_queries'])
        self.assertIsNone(prepared['unpriced_pipeline_queries']['test']['baseline_cost'])
        queries, jobs = complete_jobs(enumeration, prepared)
        self.assertNotIn('baseline:producer-0', {job['id'] for job in jobs})
        producer = prepared['online_producer_jobs'][0]
        self.assertIn('SET e.weight0', producer['cypher'])
        self.assertTrue(producer['allow_property_updates'])
        for plan in prepared['pending_plans']:
            components = plan['evidence']['components']
            self.assertEqual(components[:-1], prepared['baseline_components']['test'][:-1])
            self.assertEqual(components[-1]['role'], 'consumer')
            self.assertEqual(components[0]['job_id'], producer['id'])
        self.assertEqual(set(queries), {'test', 'producer-0'})

    def test_complete_baseline_and_every_alternative_include_the_same_set_cost(self):
        enumeration, prepared, storage, _ = fixture()
        before = copy.deepcopy(prepared)
        queries, _, _, costs = priced_fixture(enumeration, prepared)
        completed = completed_preparation(prepared, queries, costs)
        self.assertEqual(prepared, before)
        self.assertFalse(completed['unpriced_pipeline_queries'])
        problem = priced_problem(enumeration, completed, storage, costs)
        self.assertEqual(len(problem['queries']), 1)
        self.assertEqual(problem['queries'][0]['baseline_cost'], 140)
        self.assertTrue(problem['queries'][0]['plans'])
        self.assertTrue(all(plan['cost'] == 65 for plan in problem['queries'][0]['plans']))
        self.assertTrue(problem['execution_policy']['original_online_producers_retained'])
        self.assertEqual(problem['execution_policy']['online_pipeline_scope'], 'retained_original_producers_consumer_only')

    def test_shared_metadata_job_is_still_charged_once_per_request_and_order_is_preserved(self):
        enumeration, prepared, storage, _ = fixture(two_requests=True, second_producer=True)
        self.assertEqual(len(prepared['online_producer_jobs']), 2)
        self.assertEqual([c['command_id'] for c in prepared['baseline_components']['test'][:-1]], ['weight-0', 'weight-1'])
        queries, _, _, costs = priced_fixture(enumeration, prepared)
        completed = completed_preparation(prepared, queries, costs)
        problem = priced_problem(enumeration, completed, storage, costs)
        rows = {query['id']: query for query in problem['queries']}
        self.assertEqual(rows['test']['baseline_cost'], 180)
        self.assertEqual(rows['another']['baseline_cost'], 180)
        self.assertEqual(rows['test']['frequency'], '4/5')
        self.assertEqual(rows['another']['frequency'], '1/5')
        self.assertEqual(rows['another']['plans'], [])

    def test_missing_update_work_or_maintenance_gate_never_closes_the_request(self):
        enumeration, prepared, _, _ = fixture()
        _, jobs, raw, _ = priced_fixture(enumeration, prepared)
        mutations = [lambda r: r.pop('property_update_cost_contract'),
                     lambda r: r.update(no_dependent_fill_maintenance=False),
                     lambda r: r.update(has_property_updates=False),
                     lambda r: r.update(allow_property_updates=False),
                     lambda r: r['execution_cost'].update(operators=[]),
                     lambda r: r['execution_cost']['operators'][0].update(local_work=-1),
                     lambda r: r['execution_cost'].update(supported=False)]
        for change in mutations:
            changed = copy.deepcopy(raw)
            producer = next(row for row in changed['queries'] if row['has_property_updates'])
            change(producer)
            with self.assertRaises(ValueError):
                batch_costs(jobs, changed, fills=FILLS)
        with self.assertRaises(ValueError):
            batch_costs(jobs, raw)

    def test_deleting_unpriced_marker_or_reusing_a_select_score_does_not_forge_a_model(self):
        enumeration, prepared, storage, _ = fixture()
        queries, _, _, costs = priced_fixture(enumeration, prepared)
        mutated = copy.deepcopy(prepared)
        mutated['unpriced_pipeline_queries'] = {}
        mutated['missing_baselines'] = {}
        with self.assertRaises(ValueError):
            priced_problem(enumeration, mutated, storage, costs)
        for key in ('baseline_components', 'online_producer_jobs', 'retained_online_requests', 'retained_online_version'):
            mutated.pop(key)
        with self.assertRaises(ValueError):
            priced_problem(enumeration, mutated, storage, costs)
        for jid in [job['id'] for job in prepared['online_producer_jobs']]:
            changed = copy.deepcopy(costs)
            changed[jid].pop('online_update_cost_evidence')
            with self.assertRaises(ValueError):
                completed_preparation(prepared, queries, changed)

    def test_producer_drop_duplication_reordering_and_changes_are_rejected(self):
        enumeration, prepared, _, _ = fixture(second_producer=True)
        queries, _, _, costs = priced_fixture(enumeration, prepared)
        mutations = [lambda c: c.pop(0), lambda c: c.insert(0, copy.deepcopy(c[0])),
                     lambda c: c.reverse(), lambda c: c[0].update(command_sha256='0' * 64)]
        for change in mutations:
            changed = copy.deepcopy(prepared)
            change(changed['pending_plans'][0]['evidence']['components'])
            with self.assertRaises(ValueError):
                completed_preparation(changed, queries, costs)
        changed = copy.deepcopy(prepared)
        changed['online_producer_jobs'][0]['cypher'] = 'RETURN 1'
        with self.assertRaises(ValueError):
            completed_preparation(changed, queries, costs)

    def test_original_source_provenance_and_dependency_order_are_mandatory(self):
        enumeration, _, _, commands = fixture(second_producer=True)
        query_map = {q['id']: q for q in enumeration['input']['queries']}
        for mutate in [lambda qs, cs: cs['test'][0].update(cypher='RETURN 1'),
                       lambda qs, cs: cs['test'].reverse(),
                       lambda qs, cs: qs['producer-0']['provenance']['declaration'].update(sha256='0' * 64),
                       lambda qs, cs: cs['test'][0].update(source_query_id='producer-1')]:
            qs, cs = copy.deepcopy(query_map), copy.deepcopy(commands)
            mutate(qs, cs)
            with self.assertRaises(ValueError):
                retained_online_components(qs, cs)

    def test_changed_catalog_identity_and_consumer_output_cannot_close(self):
        enumeration, prepared, _, _ = fixture(second_producer=True)
        queries, _, _, costs = priced_fixture(enumeration, prepared)
        changed = copy.deepcopy(costs)
        changed[prepared['online_producer_jobs'][0]['id']]['online_update_cost_evidence']['catalog_fills_sha256'] = '0' * 64
        with self.assertRaises(ValueError):
            completed_preparation(prepared, queries, changed)
        changed = copy.deepcopy(costs)
        changed[prepared['jobs'][0]['id']]['wire_columns'] = [{'name': 'different', 'type': 'STRING'}]
        with self.assertRaises(ValueError):
            completed_preparation(prepared, queries, changed)

    def test_no_mapping_preserves_existing_pipeline_rejection(self):
        enumeration, _, _, _ = fixture()
        _, _, accesses, candidates = fixture_module.count_fixture()
        prepared = prepare_joint_jobs(enumeration, candidates, accesses)
        self.assertNotIn('online_producer_jobs', prepared)
        self.assertEqual(prepared['pending_plans'], [])
        self.assertIn('test', prepared['unpriced_pipeline_queries'])

    def test_producer_replacement_never_becomes_a_supported_component(self):
        enumeration, _, _, commands = fixture()
        producer_use = copy.deepcopy(enumeration['uses'][0])
        producer_use['source'] = producer_use['source'].replace('test/', 'producer-0/', 1)
        producer_index = len(enumeration['uses'])
        enumeration['uses'].append(producer_use)
        _, _, accesses, candidates = fixture_module.count_fixture()
        for cid, candidate in candidates.items():
            candidate['definition_key'] = cid
        prepared = prepare_joint_jobs(enumeration, candidates, accesses, online_commands=commands)
        self.assertTrue(prepared['pending_plans'])
        self.assertTrue(prepared['queries']['test']['unsupported'])
        for plan in prepared['pending_plans']:
            self.assertNotIn(producer_index, plan['evidence']['use_indices'])
            self.assertEqual(plan['evidence']['components'][:-1], prepared['baseline_components']['test'][:-1])

    def test_empty_update_can_have_zero_work_but_must_still_have_a_set_operator(self):
        enumeration, prepared, _, _ = fixture()
        _, jobs, raw, _ = priced_fixture(enumeration, prepared)
        update = next(row for row in raw['queries'] if row['has_property_updates'])
        update['execution_cost']['work'] = 0
        update['execution_cost']['operators'][0].update(input_rows=0, output_rows=0, local_work=0)
        costs = batch_costs(jobs, raw, fills=FILLS)
        self.assertEqual(costs[update['id']]['work'], 0)
        self.assertEqual(costs[update['id']]['online_update_cost_evidence']['set_property_operator_count'], 1)


if __name__ == '__main__':
    unittest.main()
