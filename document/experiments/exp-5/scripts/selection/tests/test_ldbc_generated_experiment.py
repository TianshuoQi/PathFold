"""Literal history mass, pricing separation, and visible full-request gaps."""
import copy
from fractions import Fraction
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from selection.ldbc_generated_experiment import (
    BUDGETS, DEFAULT_ROOT, Experiment, augmented_schema, canonical_job, literal_query,
    literal_workload, metadata_failures, pipeline_gaps, query_id,
    online_commands, require_complete_model, save_unchanged, sha, validate_lineage,
    maintenance_jobs, maintenance_dependencies, exclude_maintenance_dependencies,
    production_implementation_paths, native_definition_comparison, storage_budgets,
    label_capacity_evidence, require_native_resource_model,
    verify_complete_plan_admission, PLAN_ADMISSION_ARTIFACTS,
    require_existing_carrier_domain,
)
from selection.generated_costs import catalog_fills
from selection.select import METHODS, save
from myscripts.index_native_materialization import native_realizations
from selection.native_resources import apply_native_resources


def workload():
    queries = []
    for index, count in [(1, 70000), (2, 30000)]:
        cypher = "RETURN CAST('" + str(index) + "', 'INT64') AS result"
        identifier = query_id(cypher)
        queries.append(dict(id=identifier, cypher=cypher, count=count,
            frequency_exact=str(Fraction(count, 100000)), parameter_types={},
            lineage_ids=['l' + str(index)], executions=[dict(id='e' + str(index),
                template=identifier, count=count, parameters={})]))
    return dict(queries=queries, total_requests=100000)


def job(data=None):
    data = data or workload()
    return dict(queries=[dict(q, id='prepared-' + str(i)) for i, q in enumerate(data['queries'])],
        history_metadata=dict(candidate_generation_allowed=True, parameter_mode='shared'),
        limits=dict(views=2, max_generated=256, max_combinations=4096))


def model(data=None):
    data = data or workload()
    return dict(mode='plans', budget_bytes=128000000, candidates=[], conflicts=[],
        queries=[dict(id=q['id'], frequency=q['frequency_exact'], baseline_cost=100,
                      plans=[]) for q in data['queries']],
        execution_policy=dict(runtime_measurements_used_for_selection=False,
            implicit_rewrite_is_validation_only=True, kind='one_fixed_plan_per_shared_query'))


def maintenance_builds(identifiers=('a', 'b', 'c')):
    result = {}
    for identifier in identifiers:
        columns = [identifier + '_value', identifier + '_present']
        fill = 'FILL Person(' + ','.join(columns) + ') FROM (MATCH (p:Person) RETURN p.id,1,true)'
        branch = dict(target='Person', value_columns=columns[:1], presence_column=columns[1], fill=fill)
        result[identifier + '-native'] = dict(commands=[fill], branches=[branch])
    return result


def maintenance_raw(jobs, builds, failures=None):
    failures = failures or {}
    names = {cid: 'registered_' + cid for cid in builds}
    rows = []
    for job in jobs:
        dependencies = []
        for cid, status in failures.get(job['id'], {}).items():
            branch = builds[cid]['branches'][0]
            dependencies.append(dict(index_name=names[cid], target_table=branch['target'],
                target_columns=branch['value_columns'] + [branch['presence_column']],
                source_query='MATCH (p:Person) RETURN p.weight', dependency_status=status,
                reason='source_reads_or_index_owns_updated_property' if status == 'dependent' else 'unproved source'))
        row = dict(id=job['id'], ok=not dependencies, property_update_maintenance_dependencies=dependencies,
            no_dependent_fill_maintenance=not dependencies)
        if dependencies:
            row['error'] = 'Property update work is unknown with dependent or unproved FILL maintenance'
        else:
            row.update(has_property_updates=True, allow_property_updates=True,
                property_update_cost_contract='scalar_updates_without_dependent_fill_maintenance',
                logical_plan_stage='before_optimizer', cost=999999999)
        rows.append(row)
    return dict(complete=True, executes_queries=False, executes_fills=False, uses_fill_rewriter=False,
        implicit_rewrite_disabled=True, catalog_fills=catalog_fills(builds),
        registered_catalog_entries=sorted(names.values()), queries=rows)


class ExistingCarrierDomainTests(unittest.TestCase):
    def test_pair_uniqueness_cannot_assert_complete_existing_edge_coverage(self):
        prepared = job()
        prepared['constraints'] = {'relationships': [
            {'types': ['LINK'], 'unique_endpoints': True, 'no_self_loops': True}]}
        prepared['carriers'] = [dict(kind='edge', relationship_type='LINK',
            source_labels=['A'], destination_labels=['A'], unique_key=True,
            covers_all_keys=True, preserves_null=True, preserves_group_presence=True)]
        before = copy.deepcopy(prepared)
        with self.assertRaisesRegex(ValueError, 'coverage of every result pair'):
            canonical_job(prepared, workload())
        self.assertEqual(prepared, before)

    def test_actual_edge_domains_and_allocatable_derived_pairs_keep_history(self):
        prepared = job()
        prepared['carriers'] = [
            dict(kind='edge', relationship_type='LINK', covers_all_keys=False),
            dict(kind='derived_edge', relationship_type='SUMMARY', covers_all_keys=True),
            dict(kind='vertex', covers_all_keys=True)]
        result = canonical_job(prepared, workload())
        self.assertEqual(result['carriers'], prepared['carriers'])
        self.assertEqual([q['count'] for q in result['queries']], [70000, 30000])

    def test_omitted_coverage_is_conservative_but_non_boolean_claims_are_rejected(self):
        require_existing_carrier_domain(dict(carriers=[dict(kind='edge', relationship_type='R')]))
        for invalid in (True, 1, 0, 'false', None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                require_existing_carrier_domain(dict(carriers=[
                    dict(kind='edge', relationship_type='R', covers_all_keys=invalid)]))


class NativeDefinitionComparisonTests(unittest.TestCase):
    def setUp(self):
        candidates = []
        for kind in ('vertex', 'edge', 'derived_edge'):
            keys = ['key_0'] if kind == 'vertex' else ['key_0', 'key_1']
            nodes = [dict(binding='key_0', labels=['P'])]
            if kind != 'vertex':
                nodes.append(dict(binding='key_1', labels=['M']))
            source = ('MATCH (p:P) RETURN p AS key_0, count(*) AS value_0' if kind == 'vertex' else
                      'MATCH (p:P)-[:R]->(m:M) RETURN p AS key_0, m AS key_1, count(*) AS value_0')
            candidates.append(dict(id='I-'+kind, definition_key='definition-'+kind,
                kind=1, keys=keys, nodes=nodes, columns=[dict(type='INT64')], source_query=source,
                storage=dict(kind=kind, relationship_type='R', source_labels=['P'], destination_labels=['M'])))
        native, _, builds, failures = native_realizations(
            dict(candidates=candidates, uses=[], input=dict(queries=[])), {'P': 'id', 'M': 'id'})
        self.assertEqual(failures, {})
        self.catalog = dict(enumeration=native, builds=builds, failures=failures)
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            save(folder / 'native.json', native)
            save(folder / 'builds.json', builds)
            self.native, self.builds = read_json(folder / 'native.json'), read_json(folder / 'builds.json')

    def test_real_native_tuple_labels_survive_json_publication(self):
        self.assertNotEqual(self.catalog['builds'], self.builds)  # Previous guard rejected this.
        for cid in self.builds:
            self.assertIsInstance(self.catalog['builds'][cid]['branches'][0]['labels'], tuple)
            self.assertIsInstance(self.builds[cid]['branches'][0]['labels'], list)
        proof = native_definition_comparison(self.catalog, self.native, self.builds)
        self.assertEqual(proof['status'], 'passed')
        self.assertTrue(all(check['equal'] for check in proof['checks'].values()))

    def test_actual_build_differences_remain_rejected(self):
        for defect in ('ddl', 'fill', 'command_order', 'typed_label_order', 'value_columns',
                       'presence', 'missing_candidate', 'extra_metadata'):
            with self.subTest(defect=defect):
                builds = copy.deepcopy(self.builds)
                target = builds['I-derived_edge-native']
                branch = target['branches'][0]
                if defect == 'ddl': target['commands'][0] += ' changed'
                elif defect == 'fill': target['commands'][-1] += ' changed'
                elif defect == 'command_order': target['commands'].reverse()
                elif defect == 'typed_label_order': branch['labels'].reverse()
                elif defect == 'value_columns': branch['value_columns'].append('unrelated')
                elif defect == 'presence': branch['presence_column'] = 'different_presence'
                elif defect == 'missing_candidate': del builds['I-vertex-native']
                elif defect == 'extra_metadata': target['unreviewed'] = True
                proof = native_definition_comparison(self.catalog, self.native, builds)
                self.assertEqual(proof['status'], 'mismatch')
                self.assertFalse(proof['checks']['builds']['equal'])

    def test_candidate_identity_and_catalog_failures_remain_rejected(self):
        native = copy.deepcopy(self.native)
        native['candidates'][0]['definition_key'] += '-changed'
        proof = native_definition_comparison(self.catalog, native, self.builds)
        self.assertEqual(proof['status'], 'mismatch')
        self.assertFalse(proof['checks']['candidates']['equal'])
        catalog = copy.deepcopy(self.catalog)
        catalog['failures']['I-vertex-native'] = 'unsupported source'
        proof = native_definition_comparison(catalog, self.native, self.builds)
        self.assertEqual(proof['status'], 'mismatch')
        self.assertEqual(proof['catalog_failures'], catalog['failures'])


class NativeCapacityEvidenceTests(unittest.TestCase):
    def test_read_only_frontier_evidence_keeps_deleted_slots_and_rejects_changed_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            schema, statistics, raw, proof = [folder / name for name in
                ('schema.yaml', 'statistics.json', 'output.json', 'proof.json')]
            schema.write_text('schema:\n  edge_types:\n  - {type_name: R, type_id: 0}\n')
            save(statistics, {})
            capacity = dict(edge_label_frontier=4, active_edge_labels=1,
                maximum_edge_label_frontier=255, label_bits=8, source='opened_database_schema')
            save(raw, dict(native_label_capacity=capacity, complete=True, prepare_only=True,
                           executes_queries=False, queries=[]))
            value = dict(status='verified_opened_database_schema', database_snapshot_unchanged=True,
                source_schema_sha256=sha(schema), source_statistics_sha256=sha(statistics),
                evidence_sha256={str(raw): sha(raw)}, native_label_capacity=capacity, probe_output=str(raw))
            save(proof, value)
            observed, paths = label_capacity_evidence(proof, schema, statistics)
            self.assertEqual(observed['edge_label_frontier'], 4)
            self.assertEqual(set(paths), {proof, raw})
            for defect in ('snapshot', 'statistics', 'active_count', 'bits', 'missing_frontier'):
                changed = copy.deepcopy(value)
                if defect == 'snapshot': changed['database_snapshot_unchanged'] = False
                elif defect == 'statistics': changed['source_statistics_sha256'] = 'different'
                elif defect == 'active_count': changed['native_label_capacity']['active_edge_labels'] = 4
                elif defect == 'bits': changed['native_label_capacity']['label_bits'] = 16
                else: changed['native_label_capacity'].pop('edge_label_frontier')
                save(proof, changed)
                with self.subTest(defect=defect), self.assertRaises(ValueError):
                    label_capacity_evidence(proof, schema, statistics)
            save(proof, value)
            raw.write_text('changed')
            with self.assertRaisesRegex(ValueError, 'evidence changed'):
                label_capacity_evidence(proof, schema, statistics)

    def test_selected_model_must_retain_exact_resource_limits_usage_and_provenance(self):
        schema = dict(schema=dict(edge_types=[dict(type_name='R', type_id=0)]),
                      native_label_capacity=dict(edge_label_frontier=4))
        ddl = 'CREATE REL TABLE NewR(FROM P TO P)'
        builds = {'a': dict(commands=[ddl], branches=[dict(target='NewR', ddl=[ddl])])}
        model = apply_native_resources(dict(candidates=[dict(id='a', size_bytes=10)]), schema, builds)
        require_native_resource_model(model, schema, builds)
        self.assertEqual(model['resource_limits']['native_edge_labels'], 251)
        for defect in ('limits', 'resources', 'provenance'):
            changed = copy.deepcopy(model)
            if defect == 'limits': changed.pop('resource_limits')
            elif defect == 'resources': changed['candidates'][0].pop('resources')
            else: changed.pop('resource_provenance')
            with self.subTest(defect=defect), self.assertRaisesRegex(ValueError, 'resource constraints'):
                require_native_resource_model(changed, schema, builds)


class MaintenanceEligibilityTests(unittest.TestCase):
    def setUp(self):
        self.commands = {'q1': [dict(cypher='MATCH ()-[e:R]->() SET e.weight=1')],
                         'q2': [dict(cypher='MATCH ()-[e:R]->() SET e.weight=1')],
                         'q3': [dict(cypher='MATCH (p:Person) SET p.weight=2')]}
        self.jobs = maintenance_jobs(self.commands)
        self.builds = maintenance_builds()

    def test_identical_set_is_checked_once_but_no_request_price_is_produced(self):
        self.assertEqual(len(self.jobs), 2)
        self.assertTrue(all(job['allow_property_updates'] is True and job['execution_plan'] is False
                            for job in self.jobs))
        rejected, proof = maintenance_dependencies(self.jobs, self.builds,
                                                   maintenance_raw(self.jobs, self.builds))
        self.assertEqual(rejected, {})
        self.assertFalse(proof['consumes_costs'])
        self.assertNotIn('cost', json.dumps(proof).replace('consumes_costs', ''))
        self.assertEqual(proof['inspected_catalog_fills'], 3)

    def test_shared_target_uses_exact_columns_and_unknown_is_excluded(self):
        raw = maintenance_raw(self.jobs, self.builds, {
            self.jobs[0]['id']: {'a-native': 'dependent'}, self.jobs[1]['id']: {'c-native': 'unknown'}})
        rejected, _ = maintenance_dependencies(self.jobs, self.builds, raw)
        self.assertEqual(set(rejected), {'a-native', 'c-native'})
        self.assertEqual(rejected['c-native'][0]['dependency_status'], 'unknown')
        self.assertNotIn('b-native', rejected)

    def test_private_fill_state_columns_are_owned_but_unrelated_columns_are_not(self):
        raw = maintenance_raw(self.jobs, self.builds, {self.jobs[0]['id']: {'a-native': 'dependent'}})
        columns = raw['queries'][0]['property_update_maintenance_dependencies'][0]['target_columns']
        columns.append('__neug_fill_state_a_value_rows_01234567')
        rejected, _ = maintenance_dependencies(self.jobs, self.builds, raw)
        self.assertEqual(set(rejected), {'a-native'})
        self.assertEqual(rejected['a-native'][0]['target_columns'], columns)
        for extra in ('unrelated_public_property', 'b_value', columns[0]):
            changed = copy.deepcopy(raw)
            changed['queries'][0]['property_update_maintenance_dependencies'][0]['target_columns'].append(extra)
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, 'identify one'):
                maintenance_dependencies(self.jobs, self.builds, changed)

    def test_partial_or_contradictory_gate_never_certifies_catalog(self):
        for defect in ('missing_job', 'missing_fill', 'unregistered', 'missing_decision', 'numeric_bool',
                       'updates_false', 'ordinary_error', 'execution', 'rewrite', 'database'):
            raw = maintenance_raw(self.jobs, self.builds)
            row = raw['queries'][0]
            if defect == 'missing_job': raw['queries'].pop()
            elif defect == 'missing_fill': raw['catalog_fills'].pop()
            elif defect == 'unregistered': raw['registered_catalog_entries'].pop()
            elif defect == 'missing_decision': row.pop('no_dependent_fill_maintenance')
            elif defect == 'numeric_bool': row['no_dependent_fill_maintenance'] = 1
            elif defect == 'updates_false': row['has_property_updates'] = False
            elif defect == 'ordinary_error': row.update(ok=False, error='unrelated planning failure')
            elif defect == 'execution': raw['executes_queries'] = True
            elif defect == 'rewrite': raw['implicit_rewrite_disabled'] = False
            else: raw['database_path'] = '/some/database'
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                maintenance_dependencies(self.jobs, self.builds, raw)

    def test_unattributed_or_inconsistent_rejection_is_not_a_safe_empty_pool(self):
        for defect in ('missing_target', 'wrong_columns', 'wrong_index', 'wrong_status', 'claims_success', 'safe_flag'):
            raw = maintenance_raw(self.jobs, self.builds, {self.jobs[0]['id']: {'a-native': 'unknown'}})
            row = raw['queries'][0]
            entry = row['property_update_maintenance_dependencies'][0]
            if defect == 'missing_target': entry.pop('target_table')
            elif defect == 'wrong_columns': entry['target_columns'] = ['not_this_fill']
            elif defect == 'wrong_index': entry['index_name'] = 'not_registered'
            elif defect == 'wrong_status': entry['dependency_status'] = 'safe'
            elif defect == 'claims_success': row['ok'] = True
            else: row['no_dependent_fill_maintenance'] = True
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                maintenance_dependencies(self.jobs, self.builds, raw)

    def test_requires_closure_removes_uses_without_dropping_history(self):
        enumeration = dict(input=dict(queries=[dict(id='q', count=100000)]), candidates=[
            dict(id='a'), dict(id='b'), dict(id='c', requires=['a']), dict(id='d', requires=['c'])],
            uses=[dict(candidate_ids=['b', 'b']), dict(candidate_ids=['a', 'b']),
                  dict(candidate_ids=['c']), dict(candidate_ids=['d'])], conflicts=[['a', 'b']],
            candidate_workload=[dict(candidate_id='a')])
        original = copy.deepcopy(enumeration)
        native = dict(candidates=[dict(id=c['id'] + '-native', enumerated_candidate_id=c['id'])
                                  for c in enumeration['candidates']])
        current, audit = exclude_maintenance_dependencies(enumeration, native,
                                                          {'a-native': [dict(reason='updated property')]})
        self.assertEqual(enumeration, original)
        self.assertEqual([c['id'] for c in current['candidates']], ['b'])
        self.assertEqual(current['uses'], [dict(candidate_ids=['b', 'b'])])
        self.assertEqual(current['input'], original['input'])
        self.assertEqual(set(audit['rejected_candidates']), {'a', 'c', 'd'})
        self.assertNotIn('candidate_workload', current)


class LiteralHistoryContractTests(unittest.TestCase):
    def test_literals_and_comments_containing_dollars_are_ordinary_data(self):
        text = "RETURN '$country', `$identifier` // $comment\n/* $comment */"
        self.assertEqual(literal_query(dict(cypher=text)), text)
        for text in ('RETURN $country', 'RETURN $`country name`'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'parameter token'):
                literal_query(dict(cypher=text))
        with self.assertRaisesRegex(ValueError, 'parameter declarations'):
            literal_query(dict(cypher='RETURN 1', parameter_types={'unused': 'INT64'}))

    def test_unique_sql_is_owner_and_frequency_comes_from_exact_counts(self):
        original = workload()
        result = literal_workload(original)
        self.assertEqual(set(result), {query_id(q['cypher']) for q in original['queries']})
        self.assertEqual([q['frequency_exact'] for q in result.values()], ['7/10', '3/10'])
        self.assertEqual(sum(q['count'] for q in result.values()), 100000)
        duplicate = copy.deepcopy(original)
        duplicate['queries'].append(copy.deepcopy(duplicate['queries'][0]))
        with self.assertRaisesRegex(ValueError, 'aggregate each exact SQL once'):
            literal_workload(duplicate)

    def test_partial_history_and_bool_counts_cannot_be_normalized_away(self):
        for defect in ('missing_owner', 'wrong_frequency', 'bool_count', 'fractional_count', 'unaggregated_count', 'runtime_value'):
            data = workload()
            row = data['queries'][0]
            if defect == 'missing_owner':
                data['queries'].pop()
            elif defect == 'wrong_frequency':
                row['frequency_exact'] = '1/2'
            elif defect == 'bool_count':
                row['count'] = True
            elif defect == 'fractional_count':
                row['count'] = 70000.0
            elif defect == 'runtime_value':
                row['executions'][0]['parameters'] = {'country': 'China'}
            else:
                row['executions'][0]['count'] -= 1
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                literal_workload(data)

    def test_prepare_identity_mapping_preserves_source_dag_without_extra_arrivals(self):
        data, prepared = workload(), job()
        prepared['queries'][0]['computation_source_query_ids'] = ['source']
        prepared['queries'].append(dict(id='source', role='computation_source', cypher='RETURN 2 AS source',
            parameter_types={}, workload_query_ids=['prepared-0'], depends_on=[], executions=[]))
        before = copy.deepcopy(prepared)
        current = canonical_job(prepared, data)
        self.assertEqual(prepared, before)
        self.assertEqual(current['queries'][0]['id'], data['queries'][0]['id'])
        self.assertEqual(current['queries'][0]['computation_source_query_ids'], ['source'])
        self.assertEqual(current['queries'][2]['workload_query_ids'], [data['queries'][0]['id']])
        self.assertEqual(current['queries'][2]['executions'], [])

    def test_prepare_must_preserve_every_literal_count_and_generation_authority(self):
        for defect in ('missing_owner', 'count', 'template', 'specialized'):
            prepared = job()
            if defect == 'missing_owner':
                prepared['queries'].pop()
            elif defect == 'count':
                prepared['queries'][0]['executions'][0]['count'] -= 1
            elif defect == 'template':
                prepared['queries'][0]['executions'][0]['template'] = 'original-bi3'
            else:
                prepared['history_metadata']['candidate_generation_allowed'] = False
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                canonical_job(prepared, workload())

    def test_excluded_families_are_checked_through_original_lineage(self):
        data = workload()
        records = {'l' + str(i + 1): dict(query_id=q['id'], sql_sha256=q['id'][2:],
            prototype='bi' + str(i + 1), family='bi' + str(i + 1), count=q['count'])
            for i, q in enumerate(data['queries'])}
        validate_lineage(data, dict(records=records), require_all_families=False)
        for prototype, family in [('bi14', 'bi14'), ('bi14a', 'bi14'), ('bi15b', 'bi15')]:
            changed = copy.deepcopy(records)
            changed['l1'].update(prototype=prototype, family=family)
            with self.subTest(prototype=prototype), self.assertRaisesRegex(ValueError, 'excluded'):
                validate_lineage(data, dict(records=changed), require_all_families=False)
        with self.assertRaisesRegex(ValueError, '18 nonexcluded'):
            validate_lineage(data, dict(records=records))

    def test_gigabyte_budgets_are_explicit_and_shared_by_experiment_stages(self):
        self.assertIn(1000000000, BUDGETS)
        self.assertEqual(max(BUDGETS), 8000000000)
        experiment = Experiment.__new__(Experiment)
        experiment.args = SimpleNamespace(budgets=[0, 1000000000, 8000000000])
        self.assertEqual(experiment.budgets, (0, 1000000000, 8000000000))
        for values in ([], [1, 0], [0, 0], [-1, 1], [False, 1], [0, 1.0]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                storage_budgets(values)

    def test_exact_public_model_cannot_drop_queries_or_reweight_from_timings(self):
        data = workload()
        require_complete_model(model(data), data)
        for defect in ('missing', 'frequency', 'runtime', 'implicit'):
            value = model(data)
            if defect == 'missing':
                value['queries'].pop()
            elif defect == 'frequency':
                value['queries'][0]['frequency'] = '1/2'
            elif defect == 'runtime':
                value['execution_policy']['runtime_measurements_used_for_selection'] = True
            else:
                value['execution_policy']['implicit_rewrite_is_validation_only'] = False
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                require_complete_model(value, data)

    def test_pipeline_model_requires_explicit_full_request_maintenance_contract(self):
        data = workload()
        data['queries'][0]['online_pipeline'] = dict(full_request_requires_online_updates=True)
        value = model(data)
        with self.assertRaisesRegex(ValueError, 'retain original SET'):
            require_complete_model(value, data)
        value['execution_policy'].update(original_online_producers_retained=True,
            online_property_update_cost_contract='scalar_updates_without_dependent_fill_maintenance',
            online_pipeline_scope='retained_original_producers_consumer_only')
        require_complete_model(value, data)

    def producer_fixture(self):
        data = canonical_job(job(), workload())
        text = 'MATCH ()-[e:R]->() SET e.weight = 1.0'
        digest = query_id(text)[2:]
        writes = [dict(kind='edge', relationship_type='R', property='weight', type='DOUBLE',
                       key_columns=[0, 1], value_column=2)]
        producer = dict(id='original-producer', role='online_update_producer', cypher=text,
            sha256=digest, writes=writes, depends_on=[], parameter_types={}, parameters={})
        owner = data['queries'][0]
        owner['computation_source_query_ids'] = ['source']
        owner['online_pipeline'] = dict(full_request_requires_online_updates=True,
            execution_order=[producer, dict(role='consumer', cypher=owner['cypher'],
                sha256=owner['id'][2:], parameter_types={}, parameters={})])
        data['queries'].append(dict(id='source', computation_source_id='original-producer',
            role='computation_source', cypher='MATCH (a)-[:R]->(b) RETURN a,b,1.0',
            parameter_types={}, provenance=dict(declaration=dict(sha256=digest)),
            computation_source_spec=dict(catalog_projections=writes)))
        return data, producer

    def test_online_commands_keep_full_set_once_and_consumer_exact(self):
        data, producer = self.producer_fixture()
        commands = online_commands(data)
        self.assertEqual(commands[data['queries'][0]['id']], [dict(producer, source_query_id='source')])
        self.assertNotIn('RETURN a,b', commands[data['queries'][0]['id']][0]['cypher'])
        for defect in ('select_surrogate', 'omitted_source', 'write_contract', 'consumer', 'dependency'):
            changed = copy.deepcopy(data)
            stage = changed['queries'][0]['online_pipeline']['execution_order'][0]
            if defect == 'select_surrogate':
                stage['cypher'] = changed['queries'][-1]['cypher']
                stage['sha256'] = query_id(stage['cypher'])[2:]
            elif defect == 'omitted_source':
                changed['queries'][0]['computation_source_query_ids'] = []
            elif defect == 'write_contract':
                stage['writes'] = copy.deepcopy(stage['writes'])
                stage['writes'][0]['property'] = 'another_weight'
            elif defect == 'dependency':
                stage['depends_on'] = ['missing']
            else:
                changed['queries'][0]['online_pipeline']['execution_order'][-1]['cypher'] = 'RETURN 0'
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                online_commands(changed)

    def test_online_schema_additions_leave_source_schema_and_statistics_separate(self):
        data, _ = self.producer_fixture()
        source = dict(schema=dict(vertex_types=[], edge_types=[dict(type_id=0, type_name='R',
            properties=[dict(property_id=0, property_name='creationDate',
                             property_type=dict(primitive_type='DT_SIGNED_INT64'))])]))
        before = copy.deepcopy(source)
        declared, evidence = augmented_schema(data, source)
        self.assertEqual(source, before)
        properties = declared['schema']['edge_types'][0]['properties']
        self.assertEqual(properties[-1], dict(property_id=1, property_name='weight',
            property_type=dict(primitive_type='DT_DOUBLE')))
        self.assertFalse(evidence['source_values_populated'])
        self.assertFalse(evidence['source_statistics_changed'])
        malformed = copy.deepcopy(data)
        malformed['queries'][-1]['computation_source_spec']['catalog_projections'][0]['relationship_type'] = 'Unknown'
        with self.assertRaisesRegex(ValueError, 'Unknown declared producer carrier'):
            augmented_schema(malformed, source)


class CompletePlanAdmissionAttachmentTests(unittest.TestCase):
    def setUp(self):
        from selection.complete_plan_admission import VERSION, admit_complete_plan_candidates
        from selection.tests.test_complete_plan_admission import fixture, priced
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name)
        self.native, self.prepared, self.storage = fixture()
        save(self.source / 'plans/native-enumeration.json', self.native)
        save(self.source / 'plans/prepared.json', self.prepared)
        save(self.source / 'catalog/completed.json', self.storage)
        self.projected = admit_complete_plan_candidates(self.native, self.prepared, self.storage)
        self.paths = [self.source / name for name in PLAN_ADMISSION_ARTIFACTS]
        for path, value in zip(self.paths, self.projected):
            save(path, value)
        self.manifest = dict(complete_plan_candidate_gate=VERSION)
        self.generation = dict(selectable_candidate_count=len(self.projected[0]['candidates']),
                               artifact_sha256={str(path): sha(path) for path in self.paths})
        self.problem = priced(self.projected[0], self.prepared, self.projected[1])

    def test_projection_round_trip_does_not_modify_any_source_or_artifact(self):
        before = {str(path): sha(path) for path in self.source.rglob('*.json')}
        checked = verify_complete_plan_admission(self.source, self.manifest, self.generation, self.problem)
        self.assertEqual(checked, dict(enumeration=self.paths[0], storage=self.paths[1], report=self.paths[2]))
        self.assertEqual(before, {str(path): sha(path) for path in self.source.rglob('*.json')})

    def test_prepared_generation_metadata_cannot_erase_later_admission_scope(self):
        from selection.coverage import summarize_coverage
        prepared = copy.deepcopy(self.prepared)
        prepared['candidate_generation'] = dict(complete=True, truncated=False,
            scope='upstream supported grammar', reasons=[dict(reason='retained_original_evidence')])
        actual = summarize_coverage(self.projected[0], prepared)['candidate_generation']
        self.assertEqual(actual['complete_plan_admission'], self.projected[0]['complete_plan_admission'])
        self.assertEqual(actual['scope'], 'upstream supported grammar')
        self.assertIn(dict(reason='retained_original_evidence'), actual['reasons'])
        self.assertTrue(actual['complete_before_complete_plan_admission'])
        self.assertFalse(actual['complete'])
        self.assertFalse(actual['truncated'])
        self.assertTrue(prepared['candidate_generation']['complete'])

    def test_projected_ids_prices_report_and_original_roles_are_rederived(self):
        for defect in ('ids', 'prices', 'report', 'original_roles'):
            with self.subTest(defect=defect):
                for path, value in zip(self.paths, self.projected):
                    save(path, value)
                save(self.source / 'plans/prepared.json', self.prepared)
                if defect == 'original_roles':
                    changed = copy.deepcopy(self.prepared)
                    changed['pending_plans'].pop()
                    save(self.source / 'plans/prepared.json', changed)
                else:
                    number = {'ids': 0, 'prices': 1, 'report': 2}[defect]
                    changed = copy.deepcopy(self.projected[number])
                    if defect == 'ids': changed['candidates'].pop()
                    elif defect == 'prices': changed['storage']['a']['value'] += 1
                    else: changed['retained_ids'].append('orphan')
                    save(self.paths[number], changed)
                with self.assertRaisesRegex(ValueError, 'admission differs'):
                    verify_complete_plan_admission(self.source, self.manifest)

    def test_declaration_pins_and_mathematical_pool_must_match(self):
        with self.assertRaisesRegex(ValueError, 'declaration'):
            verify_complete_plan_admission(self.source, {})
        for defect in ('missing_pin', 'count', 'missing_dependency', 'orphan', 'repriced'):
            with self.subTest(defect=defect):
                generation, problem = copy.deepcopy(self.generation), copy.deepcopy(self.problem)
                if defect == 'missing_pin': generation['artifact_sha256'].pop(str(self.paths[0]))
                elif defect == 'count': generation['selectable_candidate_count'] += 1
                elif defect == 'missing_dependency': problem['candidates'].pop()
                elif defect == 'orphan': problem['candidates'].append(dict(id='orphan', size_bytes=2))
                else: problem['candidates'][0]['size_bytes'] += 1
                with self.assertRaises(ValueError):
                    verify_complete_plan_admission(self.source, self.manifest, generation, problem)

    def test_legacy_scope_requires_both_no_declaration_and_no_new_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            result = verify_complete_plan_admission(source, {})
            self.assertEqual(result['enumeration'], source / 'plans/native-enumeration.json')
            self.assertIsNone(result['report'])
            with self.assertRaisesRegex(ValueError, 'missing'):
                verify_complete_plan_admission(source, self.manifest)


class IndependentStageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def instance(self):
        value = Experiment.__new__(Experiment)
        value.root, value.source = self.root, self.root / 'source'
        value.manifest = {}
        value.engine = self.root / 'fake-engine'
        value.workload, value.job = workload(), canonical_job(job(), workload())
        value.args = SimpleNamespace(exact_timeout=1, workers=1, batch_size=64, timeout=1)
        value.verify = lambda: None
        value.require_generation = lambda: None
        value.metadata_environment = lambda: None
        save(value.source / 'plans/prepared.json', dict(unpriced_pipeline_queries={}))
        save(value.source / 'plans/native-enumeration.json', dict(candidates=[]))
        return value

    def test_role_admission_routes_projected_ids_and_prices_with_full_catalogue(self):
        from selection.complete_plan_admission import VERSION, admit_complete_plan_candidates
        from selection.tests.test_complete_plan_admission import fixture
        value = self.instance()
        native, prepared, storage = fixture()
        prepared['unpriced_pipeline_queries'] = {}
        save(value.source / 'plans/native-enumeration.json', native)
        save(value.source / 'plans/prepared.json', prepared)
        save(value.source / 'catalog/completed.json', storage)
        for name, document in zip(PLAN_ADMISSION_ARTIFACTS,
                                 admit_complete_plan_candidates(native, prepared, storage)):
            save(value.source / name, document)
        value.manifest['complete_plan_candidate_gate'] = VERSION

        def estimate(arguments):
            self.assertEqual(arguments.enumeration, value.source / 'plans/selection-enumeration.json')
            self.assertEqual(arguments.storage, value.source / 'plans/selection-storage.json')
            self.assertEqual(arguments.builds, value.source / 'plans/native-builds.json')
            self.assertEqual(arguments.prepared, value.source / 'plans/prepared.json')
            self.assertEqual(arguments.schema, value.source / 'catalog/schema.yaml')
            self.assertEqual(arguments.statistics, value.source / 'catalog/statistics.json')
            self.assertEqual(read_json(value.source / 'catalog/completed.json'), storage)
            self.assertEqual(read_json(arguments.prepared), prepared)
            raise RuntimeError('metadata pricing sentinel')

        with patch('selection.ldbc_generated_experiment.generated_costs.estimate', side_effect=estimate):
            with self.assertRaisesRegex(RuntimeError, 'metadata pricing sentinel'):
                value.estimate()
        self.assertFalse((value.root / 'estimate-complete.json').exists())

    def test_production_hashes_keep_pricing_core_and_exclude_only_standalone_normalizer(self):
        repository = Path(__file__).resolve().parents[2]
        paths = {path.relative_to(repository).as_posix() for path in production_implementation_paths(repository)}
        self.assertTrue({'selection/generated_costs.py', 'selection/estimate.py', 'selection/budget.py',
                         'selection/generate_rewrites.py', 'selection/ldbc_generated_experiment.py',
                         'myscripts/estimate_joint_index_plans.py'} <= paths)
        all_paths = {path.relative_to(repository).as_posix() for folder in ('selection', 'myscripts')
                     for path in (repository / folder).glob('*.py')}
        self.assertEqual(all_paths - paths, {'selection/normalize_owned_baseline.py'})
        (self.root / 'selection').mkdir()
        (self.root / 'myscripts').mkdir()
        (self.root / 'selection/normalize_owned_baseline.py').write_text('')
        (self.root / 'selection/cost.py').write_text('from . import normalize_owned_baseline\n')
        with self.assertRaisesRegex(ValueError, 'now imports excluded'):
            production_implementation_paths(self.root)

    def test_pipeline_gap_preserves_original_set_and_never_invents_baseline(self):
        value = self.instance()
        producer = dict(role='online_update_producer', cypher='MATCH ()-[e:R]->() SET e.weight=1')
        value.job['queries'][0]['online_pipeline'] = dict(execution_order=[producer],
            full_request_requires_online_updates=True)
        with patch('selection.ldbc_generated_experiment.generated_costs.estimate',
                   side_effect=AssertionError('pipeline must fail before metadata pricing')):
            with self.assertRaisesRegex(ValueError, 'remain unpriced'):
                value.estimate()
        report = json.loads((self.root / 'capability-gaps.json').read_text())
        self.assertEqual(report['gaps'][0]['online_pipeline']['execution_order'][0], producer)
        self.assertIsNone(report['gaps'][0]['baseline_cost'])
        self.assertFalse(report['requests_removed'])
        self.assertFalse((self.root / 'estimate-complete.json').exists())

    def test_maintenance_pool_rechecks_all_retained_fills_before_composition(self):
        value = self.instance()
        value.commands = {'q': [dict(cypher='MATCH ()-[e:R]->() SET e.weight=1')]}
        save(value.source / 'prepare/statistics.json', {})
        (value.source / 'prepare/schema.yaml').write_text('schema: {}\n')
        enumeration = dict(input=dict(queries=[dict(id='q', count=100000)]),
            candidates=[dict(id='a'), dict(id='b'), dict(id='c', requires=['a'])],
            uses=[dict(candidate_ids=['a']), dict(candidate_ids=['b']), dict(candidate_ids=['c'])])
        calls = []

        def catalog(pool, *_):
            ids = [row['id'] for row in pool['candidates']]
            native = dict(candidates=[dict(id=cid + '-native', enumerated_candidate_id=cid) for cid in ids])
            return dict(enumeration=native, builds=maintenance_builds(ids), schema={'schema': {}},
                        statistics={}, failures={})

        def probe(name, request, folder):
            calls.append(copy.deepcopy(request))
            self.assertEqual(name, 'estimate_index_queries')
            self.assertNotIn('database_path', request)
            self.assertTrue(all(row['execution_plan'] is False for row in request['queries']))
            builds = read_json(folder / 'native-builds.json')
            failures = {request['queries'][0]['id']: {'a-native': 'dependent'}} if len(calls) == 1 else {}
            result = maintenance_raw(request['queries'], builds, failures)
            save(folder / 'input.json', request)
            save(folder / 'result.json', result)
            return result

        with patch('selection.ldbc_generated_experiment.admit', return_value=(enumeration, {'scope': 'test'})), \
                patch('selection.ldbc_generated_experiment.hypothetical_native_catalog', side_effect=catalog), \
                patch.object(value, 'run_metadata', side_effect=probe):
            path = value.maintenance_pool(enumeration, {})
        self.assertEqual([len(request['catalog_fills']) for request in calls], [3, 1])
        self.assertEqual(calls[0]['queries'], calls[1]['queries'])
        self.assertEqual([row['id'] for row in read_json(path)['candidates']], ['b'])
        audit = read_json(value.source / 'maintenance/completed.json')
        self.assertEqual(audit['status'], 'passed')
        self.assertEqual(set(audit['rejected_candidates']), {'a', 'c'})
        self.assertFalse(audit['checks']['retained']['consumes_costs'])
        self.assertEqual(audit['eligible_enumeration_sha256'], sha(path))

    def test_generator_pipeline_gap_survives_even_without_history_annotation(self):
        prepared = dict(unpriced_pipeline_queries={'q': dict(source_ids=['producer'], baseline_cost=None)})
        gaps = pipeline_gaps(canonical_job(job(), workload()), prepared)
        self.assertEqual(gaps[0]['code'], 'generator_unpriced_pipeline')
        self.assertIsNone(gaps[0]['baseline_cost'])

    def test_independent_pricing_receives_only_generated_metadata_paths(self):
        value = self.instance()

        def estimate(arguments):
            self.assertEqual(arguments.enumeration, value.source / 'plans/native-enumeration.json')
            self.assertEqual(arguments.engine, value.engine / 'estimate_index_queries')
            self.assertFalse(hasattr(arguments, 'database'))
            self.assertFalse(hasattr(arguments, 'rewrite_probe'))
            save(self.root / 'estimated/problem.json', model())
            return dict(status='passed', priced_jobs=2)

        with patch('selection.ldbc_generated_experiment.generated_costs.estimate', side_effect=estimate):
            value.estimate()
        record = json.loads((self.root / 'estimate-complete.json').read_text())
        self.assertEqual(record['problem_sha256'], sha(self.root / 'estimated/problem.json'))
        self.assertEqual(record['request_count'], 100000)

    def test_unsupported_operator_remains_a_named_error_not_a_default_price(self):
        value = self.instance()

        def fail(_):
            save(self.root / 'estimated/batches/0000/result.json', dict(queries=[
                dict(id='baseline:q', ok=True, execution_cost=dict(supported=False, reason='unsupported ORDER_BY')),
                dict(id='plan:r', ok=False, error='binding failed')]))
            raise ValueError('Unsupported execution work')

        with patch('selection.ldbc_generated_experiment.generated_costs.estimate', side_effect=fail):
            with self.assertRaisesRegex(ValueError, 'Unsupported'):
                value.estimate()
        report = json.loads((self.root / 'capability-gaps.json').read_text())
        self.assertEqual({r['job_id'] for r in report['gaps']}, {'baseline:q', 'plan:r'})
        self.assertFalse(report['complete_workload_priced'])
        self.assertFalse((self.root / 'estimate-complete.json').exists())

    def test_opt_in_does_not_override_a_still_unpriced_producer_ledger(self):
        value = self.instance()
        value.args.retain_original_producers = True
        qid = value.job['queries'][0]['id']
        pipeline = dict(full_request_requires_online_updates=True)
        value.job['queries'][0]['online_pipeline'] = pipeline
        value.workload['queries'][0]['online_pipeline'] = pipeline
        value.commands = {qid: [dict(cypher='MATCH ()-[e:R]->() SET e.weight=1')]}
        record = dict(original_commands=value.commands[qid])
        save(value.source / 'plans/prepared.json', dict(retained_online_version='retained_original_scalar_set_producers_v1',
            retained_online_requests={qid: record}, unpriced_pipeline_queries={qid: 'pending SET'}))

        def estimate(_):
            problem = model(value.workload)
            problem['execution_policy'].update(original_online_producers_retained=True,
                online_property_update_cost_contract='scalar_updates_without_dependent_fill_maintenance',
                online_pipeline_scope='retained_original_producers_consumer_only')
            save(self.root / 'estimated/problem.json', problem)
            save(self.root / 'estimated/completed-preparation.json', dict(
                retained_online_requests={qid: record}, unpriced_pipeline_queries={qid: 'still pending'},
                online_update_cost_evidence={'not_a_proof': True}))
            return dict(status='passed')

        with patch('selection.ldbc_generated_experiment.generated_costs.estimate', side_effect=estimate):
            with self.assertRaisesRegex(ValueError, 'lack completed'):
                value.estimate()
        self.assertFalse((self.root / 'estimate-complete.json').exists())

    def test_all_four_methods_share_literal_problem_and_exact_native_pool(self):
        value = self.instance()
        save(self.root / 'estimated/problem.json', model())
        save(self.root / 'estimate-complete.json', dict(status='passed',
             problem_sha256=sha(self.root / 'estimated/problem.json')))

        def solve(problem, budgets, output, **kwargs):
            self.assertEqual(problem, model())
            self.assertEqual(tuple(budgets), BUDGETS)
            self.assertEqual(set(kwargs['methods']), set(METHODS))
            self.assertEqual(kwargs['universe_mapping'], 'exact')
            for budget in budgets:
                for method in METHODS.values():
                    save(output / str(budget) / method / 'deployment-selection.json', dict(selected=[]))
            return [dict(budget_bytes=b, method=m, selection_status='completed')
                    for b in budgets for m in METHODS.values()]

        with patch('selection.ldbc_generated_experiment.solve_budgets', side_effect=solve), \
                patch.object(value, 'run_metadata', side_effect=AssertionError('selection cannot call engine')):
            record = value.select()
        self.assertEqual(record['method_budget_cases'], len(BUDGETS) * len(METHODS))
        self.assertEqual(record['implicit_rewrite_searches'], 0)
        self.assertEqual(record['database_queries'], 0)

    def test_missing_exact_certificate_stays_incomplete(self):
        value = self.instance()
        save(self.root / 'estimated/problem.json', model())
        save(self.root / 'estimate-complete.json', dict(status='passed',
             problem_sha256=sha(self.root / 'estimated/problem.json')))
        rows = [dict(budget_bytes=b, method=m, selection_status='completed')
                for b in BUDGETS for m in METHODS.values()]
        rows[-1]['selection_status'] = 'optimum_not_established'
        for row in rows[:-1]:
            save(self.root / 'selections' / str(row['budget_bytes']) / row['method'] / 'deployment-selection.json',
                 dict(selected=[]))
        with patch('selection.ldbc_generated_experiment.solve_budgets', return_value=rows):
            with self.assertRaisesRegex(ValueError, 'certificate is incomplete'):
                value.select()
        self.assertEqual(read_json(self.root / 'selection-complete.json')['status'], 'incomplete_exact_certificate')

    def test_changed_generated_artifacts_are_not_silently_overwritten(self):
        path = self.root / 'job.json'
        save_unchanged(path, dict(count=1))
        save_unchanged(path, dict(count=1))
        with self.assertRaisesRegex(ValueError, 'artifact changed'):
            save_unchanged(path, dict(count=2))
        self.assertEqual(read_json(path), dict(count=1))


def read_json(path):
    return json.loads(path.read_text())


if __name__ == '__main__':
    unittest.main()
