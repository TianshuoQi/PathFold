"""Complete SET alternatives keep writes, command order and independently priced proofs."""
import copy
import itertools
import unittest
import sys

from selection.engine_root import engine_available, engine_root
if not engine_available():
    raise unittest.SkipTest('needs the PathFold engine source (PATHFOLD_SOURCE)')
if str(engine_root()) not in sys.path:
    sys.path.append(str(engine_root()))  # engine tests/ only; myscripts stays this copy
from unittest.mock import patch

from selection.producer_recipes import VERSION, catalog_owners, compose, digest, sha_text
from selection.generated_costs import batch_costs, complete_jobs, completed_preparation
from selection.estimate import priced_problem
from selection.tests.test_retained_online_costs import fixture, priced_fixture, FILLS


def recipe_fixture(*, max_combinations=None, **kwargs):
    enumeration, prepared, storage, commands = fixture(**kwargs)
    if max_combinations is not None:
        prepared['limits']['max_combinations'] = max_combinations
    recipes = []
    for index, original in enumerate(prepared['online_producer_jobs']):
        choice = 'terminal-set/0/5:fill' + str(index) + '/rel/weight' + str(index)
        job = dict(original, id='recipe-' + str(index), index_rewrite_recipe=[choice],
                   online_producer_original_job_id=original['id'])
        source = 'MATCH (a)-[:K]->(b) WITH DISTINCT a,b RETURN a,b,1'
        proof = dict(version=1, recipe=choice, original_command_sha256=sha_text(original['cypher']),
            query_branch=0, set_items=1, set_operator_count=1, set_local_work=20,
            catalog_maintenance_independent=True, target_kind='REL',
            identity_rule='same_physical_relationship_one_write_per_group',
            multiplicity_rule='distinct_endpoint_seed', target_table='KNOWS',
            target_property='weight' + str(index), target_value_type='DOUBLE', target_binding='rel',
            value_structural_key='literal:1', source_query=source, source_query_sha256=sha_text(source),
            index_name='fill' + str(index), used_native_entries=['fill' + str(index)],
            target_table_id=3, target_column_id=index, set_operator_count_unused=0)
        recipes.append(dict(job=job, requires=['likes' if index == 0 else 'replies'], proof=proof))
    discovered = dict(version=VERSION, prices_consumed=False, complete_for_supported_grammar=True,
                      recipes=recipes, catalog_fills_sha256=digest(FILLS))
    return enumeration, compose(prepared, enumeration, discovered), storage, commands, prepared


def recipe_prices(enumeration, prepared):
    # Reuse baseline rows from the established complete-request test fixture,
    # then add independently exported full SET rows for the new jobs.
    old = copy.deepcopy(prepared)
    old['jobs'] = [job for job in old['jobs'] if not job.get('index_rewrite_recipe')]
    _, _, raw, _ = priced_fixture(enumeration, old)
    queries, jobs = complete_jobs(enumeration, prepared)
    by_id = {job['id']: job for job in jobs}
    update = next(row for row in raw['queries'] if row['has_property_updates'])
    raw['uses_fill_rewriter'] = True
    for job in jobs:
        if not job.get('index_rewrite_recipe'):
            continue
        row = copy.deepcopy(update)
        row.update(id=job['id'], index_rewrite_recipe=job['index_rewrite_recipe'],
            index_rewrite_recipe_discovery=False,
            property_update_read_prefix_proof=copy.deepcopy(job['online_producer_recipe_proof']),
            original_command_sha256=sha_text(job['cypher']))
        row['execution_cost']['work'] = 22
        row['index_rewrite_search']['scope'] = 'explicit_complete_set_recipe_no_cost_search'
        raw['queries'].append(row)
    return queries, jobs, raw, batch_costs(jobs, raw, fills=FILLS)


class ProducerRecipesTests(unittest.TestCase):
    def test_combination_limit_stops_enumeration_before_materializing_product(self):
        product = itertools.product

        def bounded_product(*iterables):
            for index, combination in enumerate(product(*iterables)):
                if index >= 3:
                    raise AssertionError('Combination limit did not stop producer enumeration')
                yield combination

        with patch('selection.producer_recipes.itertools.product', side_effect=bounded_product):
            _, prepared, _, _, _ = recipe_fixture(second_producer=True, max_combinations=1)
        report = prepared['online_producer_recipe_generation']['queries']['test']
        self.assertTrue(report['truncated'])
        self.assertEqual(report['examined'], 2)
        self.assertIn('max_combinations_set_recipes', report['truncation_reasons'])

    def test_distinct_source_compiler_replays_proof_and_keeps_parallel_write_count(self):
        from myscripts.index_online_request_costs import compile_terminal_edge_update
        from myscripts.index_terminal_source_normalization import derive_terminal_edge_source
        from tests.unittest.test_index_online_request_costs import UPDATE, source, carrier
        normalized = derive_terminal_edge_source(UPDATE, expected_sha256=sha_text(UPDATE))
        query = source(query=normalized['cypher'])
        query['computation_source_spec']['automatic_source_normalization'] = {
            key: value for key, value in normalized.items() if key != 'cypher'}
        contract = dict(carrier(count=7), unique_endpoints=False)
        compiled = compile_terminal_edge_update(query, UPDATE, contract)
        self.assertEqual(compiled['assignment_rows'], 7)
        self.assertFalse(compiled['endpoint_uniqueness_required'])
        self.assertIn('RETURN `r` AS __online_carrier', compiled['read_cypher'])
        for mutate in [lambda q: q.update(cypher=q['cypher'].replace('WITH DISTINCT', 'WITH')),
                       lambda q: q['computation_source_spec']['automatic_source_normalization'].update(
                           original_sha256='0' * 64),
                       lambda q: q['computation_source_spec']['automatic_source_normalization'].update(
                           external_uniqueness_required=True)]:
            changed = copy.deepcopy(query)
            mutate(changed)
            with self.assertRaises(ValueError):
                compile_terminal_edge_update(changed, UPDATE, contract)

    def test_producer_only_and_joint_alternatives_charge_real_set_and_full_consumer(self):
        enumeration, prepared, storage, _, before = recipe_fixture()
        self.assertEqual(prepared['baseline_components'], before['baseline_components'])
        self.assertEqual(prepared['online_producer_jobs'], before['online_producer_jobs'])
        queries, _, _, costs = recipe_prices(enumeration, prepared)
        completed = completed_preparation(prepared, queries, costs)
        problem = priced_problem(enumeration, completed, storage, costs)
        self.assertEqual(problem['queries'][0]['baseline_cost'], 140)
        values = {plan['cost'] for plan in problem['queries'][0]['plans']}
        self.assertTrue({65, 122, 47} <= values)
        self.assertEqual(problem['execution_policy']['online_pipeline_scope'],
                         'retained_original_commands_complete_set_recipes')
        self.assertTrue(all(job['cypher'] == before['online_producer_jobs'][0]['cypher']
            for job in prepared['jobs'] if job.get('index_rewrite_recipe')))

    def test_shared_recipe_keeps_original_dependency_order_and_charges_each_request(self):
        enumeration, prepared, storage, _, before = recipe_fixture(two_requests=True, second_producer=True)
        queries, _, _, costs = recipe_prices(enumeration, prepared)
        complete = completed_preparation(prepared, queries, costs)
        model = priced_problem(enumeration, complete, storage, costs)
        for query in model['queries']:
            self.assertEqual(query['baseline_cost'], 180)
            self.assertIn(144, {plan['cost'] for plan in query['plans']})
        for plan in prepared['pending_plans']:
            self.assertEqual([component['command_id'] for component in plan['evidence']['components'][:-1]],
                             ['weight-0', 'weight-1'])
        self.assertEqual(len([job for job in prepared['jobs'] if job.get('index_rewrite_recipe')]), 2)

    def test_independent_pricing_requires_the_generation_catalog(self):
        enumeration, prepared, storage, _, _ = recipe_fixture()
        queries, _, _, costs = recipe_prices(enumeration, prepared)
        for changed_hash in ['0' * 64, None]:
            changed = copy.deepcopy(prepared)
            changed['online_producer_recipe_generation']['catalog_fills_sha256'] = changed_hash
            with self.assertRaisesRegex(ValueError, 'different candidate catalogs'):
                complete = completed_preparation(changed, queries, costs)
                priced_problem(enumeration, complete, storage, costs)

    def test_set_proof_cost_search_command_and_work_tampering_fail_closed(self):
        enumeration, prepared, _, _, _ = recipe_fixture()
        _, jobs, raw, _ = recipe_prices(enumeration, prepared)
        mutations = [lambda row: row.pop('property_update_read_prefix_proof'),
            lambda row: row['property_update_read_prefix_proof'].update(original_command_sha256='0' * 64),
            lambda row: row['property_update_read_prefix_proof'].update(identity_rule='endpoint_pair_only'),
            lambda row: row['property_update_read_prefix_proof'].update(set_operator_count=0),
            lambda row: row['property_update_read_prefix_proof'].update(source_query='RETURN 1'),
            lambda row: row['index_rewrite_search'].update(compared=True, alternatives=3),
            lambda row: row['execution_cost'].update(operators=[]),
            lambda row: row['execution_cost']['operators'][0].update(local_work=0),
            lambda row: row.update(index_rewrite_recipe=['terminal-set/changed'])]
        for mutation in mutations:
            changed = copy.deepcopy(raw)
            row = next(row for row in changed['queries'] if row['id'].startswith('recipe-'))
            mutation(row)
            with self.assertRaises(ValueError):
                batch_costs(jobs, changed, fills=FILLS)

    def test_missing_candidate_and_dropped_or_reordered_producer_are_rejected(self):
        enumeration, prepared, _, _, _ = recipe_fixture(second_producer=True)
        queries, _, _, costs = recipe_prices(enumeration, prepared)
        mutations = [lambda plan: plan['evidence']['components'].pop(0),
            lambda plan: plan['evidence']['components'].reverse(),
            lambda plan: plan.update(requires=[]),
            lambda plan: plan['evidence']['components'][0].update(command_sha256='0' * 64),
            lambda plan: plan['evidence'].update(producer_rewrites=[])]
        for mutation in mutations:
            changed = copy.deepcopy(prepared)
            plan = next(plan for plan in changed['pending_plans'] if plan['evidence'].get('producer_rewrites'))
            mutation(plan)
            with self.assertRaises(ValueError):
                completed_preparation(changed, queries, costs)

    def test_destination_ownership_uses_public_and_private_columns_not_name_guessing(self):
        builds = {'edge': dict(branches=[dict(target='KNOWS', value_columns=['v'], presence_column='p')]),
                  'path': dict(branches=[dict(target='ROOT', value_columns=[], presence_column=None)])}
        def definition(name, table, columns):
            return dict(index_name=name, target_table=table, target_columns=columns,
                        source_query='MATCH (a) RETURN a', source_query_sha256=sha_text('MATCH (a) RETURN a'))
        definitions = [definition('opaque-name', 'KNOWS', ['v', 'p', '__neug_fill_state_count']),
                       definition('opaque-empty', 'ROOT', [])]
        self.assertEqual({key: value['candidate_id'] for key, value in catalog_owners(builds, definitions).items()},
                         {'opaque-name': 'edge', 'opaque-empty': 'path'})
        for columns in [['p', 'v'], ['v', 'p', 'unrelated'], ['v', 'p', 'v']]:
            changed = copy.deepcopy(definitions)
            changed[0]['target_columns'] = columns
            with self.assertRaises(ValueError):
                catalog_owners(builds, changed)


if __name__ == '__main__':
    unittest.main()
