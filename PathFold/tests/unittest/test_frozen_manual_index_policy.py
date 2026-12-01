"""Original fixed17 policy invariants and nonempty original-carrier reads."""
import copy
from fractions import Fraction
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts import frozen_manual_index_policy as m
from myscripts import manual_index_catalog as manual
from myscripts.enumerate_bi_history import instantiate_query
from myscripts.index_runtime_batches import runner_environment
from tests.unittest.test_manual_index_catalog import shared_workload


def manifest():
    return json.loads((manual.TEMPLATE_ROOT / 'enumeration/manifest-with-provenance.json').read_text())


class FixedPolicyTests(unittest.TestCase):
    def history(self):
        enum = shared_workload()
        for q in enum['input']['queries']:
            template = q['templates'][0]
            params = {name: None for name in q['parameter_types']}
            for name in manifest()['templates'][template].get('structural_parameters', []):
                params[name] = 3
            q['executions'] = [{'template': template, 'parameters': params, 'count': 10}]
        enum['input']['history_metadata'] = {'arrival_summary': {'window_count': 10, 'window_seconds': 1}}
        return enum

    def test_full17_builds_original_names_and_full_request_contract(self):
        enum = self.history()
        before = copy.deepcopy(enum)
        policy = m.prepare_frozen_manual_policy(enum)
        self.assertEqual(enum, before)
        self.assertEqual(len(policy['selected']), 17)
        self.assertEqual(len(policy['builds']), 17)
        catalog = manual.make_catalog()
        self.assertEqual(policy['build_order'], manual.dependency_closure(catalog, [c['id'] for c in catalog['candidates']]))
        self.assertEqual(sum(len(x['commands']) for x in policy['builds'].values()), 41)
        self.assertFalse(policy['validation']['assumes_original_static_defaults'])
        self.assertTrue(all(not manual.runtime_markers(command) for value in policy['builds'].values() for command in value['commands']))
        self.assertEqual(policy['physical_backend'], 'native_original')
        self.assertFalse(policy['subset_selection_performed'])
        self.assertEqual(len(policy['requests']), 20)
        self.assertEqual(sum(Fraction(r['weight']) for r in policy['requests']), 20)
        pipelines = [r for r in policy['requests'] if r['pipeline_contract'] == 'full_request']
        self.assertEqual({r['template_id'] for r in pipelines}, {'bi15a', 'bi19a', 'bi20'})
        for request in pipelines:
            self.assertEqual(len(request['baseline']['online_commands']), 1)
            self.assertFalse(request['selected']['online_commands'])
            self.assertFalse(request['prerequisites_verified'])
        self.assertTrue(all(not manual.runtime_markers(r[a]['cypher']) for r in policy['requests'] for a in ('baseline', 'selected')))
        self.assertTrue(all('iv_M-' not in r['selected']['cypher'] for r in policy['requests']))
        self.assertEqual(len(policy['baseline_schema_commands']), 3)

    def test_request_cap_never_prunes_original_builds(self):
        policy = m.prepare_frozen_manual_policy(self.history(), max_parameters_per_template=1, query_prefixes=['bi5-'])
        self.assertEqual(len(policy['requests']), 1)
        self.assertEqual(len(policy['selected']), 17)
        self.assertEqual(len(policy['builds']), 17)
        self.assertEqual(policy['requests'][0]['weight'], '1')

    def test_manual_output_contract_uses_baseline_wire_names_with_source_provenance(self):
        enum = self.history()
        original = m.prepare_frozen_manual_policy(enum)
        provenance = {'source': 'baseline-execution-schema.json', 'sha256': 'a' * 64,
                      'mode': 'parameterized_execution_schema'}
        policy = m.prepare_frozen_manual_policy(enum,
            baseline_output_columns={'bi17-shared': ['_actual_person1.id', 'messageCount']},
            baseline_output_columns_provenance=provenance)
        before = next(p for p in original['policies'] if p['query_id'] == 'bi17-shared')
        after = next(p for p in policy['policies'] if p['query_id'] == 'bi17-shared')
        self.assertEqual(before['baseline'], after['baseline'])
        self.assertEqual(before['read_requires'], after['read_requires'])
        self.assertIn('AS `_actual_person1.id`', after['selected']['cypher'])
        self.assertIn('$delta', after['selected']['cypher'])
        self.assertIn('$tag', after['selected']['cypher'])
        correction = after['output_contract_correction']
        self.assertEqual(correction['original_manual_cypher'], before['selected']['cypher'])
        self.assertEqual(correction['provenance'], provenance)
        self.assertEqual(correction['baseline_cypher_sha256'], m.hashlib.sha256(before['baseline']['cypher'].encode()).hexdigest())
        self.assertEqual(policy['manual_output_contract_corrections']['bi17-shared'], correction)
        with self.assertRaisesRegex(ValueError, 'known business'):
            m.prepare_frozen_manual_policy(enum, baseline_output_columns={'missing': ['x']})

    def test_runtime_build_and_original_query_drift_are_rejected(self):
        catalog = manual.make_catalog()
        bad = copy.deepcopy(catalog)
        bad['candidates'][0]['build_statement'] += ' RETURN $runtime'
        with self.assertRaisesRegex(ValueError, 'Runtime parameter'):
            m.prepare_frozen_manual_policy(self.history(), bad)
        bad = copy.deepcopy(catalog)
        entry = next(q for q in bad['queries'] if q['template_id'] == 'bi3')
        next(f for f in entry['query_files'] if f['file'] == 'bi3/pathfold.cypher')['sha256'] = 'changed'
        query = shared_workload({'bi3'})['input']['queries'][0]
        with self.assertRaisesRegex(ValueError, 'fingerprint changed'):
            m.original_query_policy(query, bad, manifest())

    def test_structural_bounds_and_temporal_clauses_remain_online(self):
        catalog = manual.make_catalog()
        for query in shared_workload({'bi10', 'bi11', 'bi13', 'bi17'})['input']['queries']:
            policy = m.original_query_policy(query, catalog, manifest())
            selected = policy['selected']['cypher']
            if query['templates'][0] == 'bi10':
                self.assertIn('SHORTEST 1..3', selected)
                self.assertIn('$personId', selected)
                self.assertIn('expertCandidatePerson.countryName', selected)
                self.assertEqual(selected.count('countryName_present:true'), 1)
            elif query['templates'][0] == 'bi11':
                self.assertEqual(selected.count('$startDate'), 3)
                self.assertEqual(selected.count('$endDate'), 3)
                self.assertEqual(selected.count('countryName:$country'), 3)
                self.assertEqual(selected.count('countryName_present:true'), 3)
            elif query['templates'][0] == 'bi13':
                self.assertIn('OPTIONAL', selected)
                self.assertIn('$endDate', selected)
                self.assertEqual(selected.count('countryName_present:true'), 1)
            else:
                self.assertEqual(selected.count('[:ROOT_FORUM]'), 2)
                self.assertIn('$delta', selected)

    def test_declared_holdout_keeps_external_weight_and_rejects_training_overlap(self):
        policy = m.prepare_frozen_manual_policy(self.history())
        shared = next(p for p in policy['policies'] if p['template_id'] == 'bi5')
        spec, params = manifest()['templates']['bi5'], {'tag': 'new-holdout-tag'}
        iid = 'declared-heldout-instance'
        row = {'id': iid, 'shared_query_id': shared['query_id'], 'template_id': 'bi5',
               'parameters': params, 'parameter_spec': spec,
               'parameter_sha256': m.digest([spec['parameter_types'], params]),
               'cypher': m.bind_query_parameters(shared['baseline']['cypher'], spec, params)}
        task = {'pool': 'fixed_original_manual', 'instance_id': iid, 'parameter_record': iid,
                'shared_query_id': row['shared_query_id'], 'template_id': 'bi5',
                'parameter_sha256': row['parameter_sha256'], 'weight_per_second': '17/13'}
        actual = m.bind_declared_holdout(policy, {iid: row}, [task])
        self.assertEqual(actual['requests'][0]['weight'], '17/13')
        self.assertEqual(actual['requests'][0]['parameters'], params)
        self.assertEqual(actual['builds'], policy['builds'])
        self.assertEqual(actual['selected'], policy['selected'])
        self.assertEqual(actual['coverage']['training_overlap'], 0)
        overlap = copy.deepcopy(row)
        overlap['parameters'] = {'tag': None}
        overlap['parameter_sha256'] = m.digest([spec['parameter_types'], overlap['parameters']])
        bad_task = {**task, 'parameter_sha256': overlap['parameter_sha256']}
        with self.assertRaisesRegex(ValueError, 'overlap training'):
            m.bind_declared_holdout(policy, {iid: overlap}, [bad_task])
        with self.assertRaisesRegex(ValueError, 'fingerprint'):
            m.bind_declared_holdout(policy, {iid: {**row, 'parameters': {'tag': 'different'}}}, [task])

    def test_common_baseline_exact_order_metadata_and_schema_without_changing_manual(self):
        policy = m.prepare_frozen_manual_policy(self.history())
        reference = {'selected': [], 'requests': copy.deepcopy(list(reversed(policy['requests']))),
                     'baseline_schema_commands': ['ALTER TABLE KNOWS ADD weight DOUBLE;']}
        for row in reference['requests']:
            row['baseline']['id'] = row['id']
            row['baseline']['evidence'] = {'preserve_exactly': True}
        aligned = m.align_common_baseline(policy, reference)
        self.assertEqual([r['id'] for r in aligned['requests']], [r['id'] for r in reference['requests']])
        self.assertEqual([r['baseline'] for r in aligned['requests']], [r['baseline'] for r in reference['requests']])
        self.assertEqual(aligned['baseline_schema_commands'], reference['baseline_schema_commands'])
        self.assertEqual(aligned['builds'], policy['builds'])
        self.assertEqual({r['id']: r['selected'] for r in aligned['requests']},
                         {r['id']: r['selected'] for r in policy['requests']})
        bad = copy.deepcopy(reference)
        bad['requests'][0]['weight'] = '123456'
        with self.assertRaisesRegex(ValueError, 'weight differs'):
            m.align_common_baseline(policy, bad)
        bad = copy.deepcopy(reference)
        bad['requests'][0]['baseline']['cypher'] = 'RETURN 42'
        with self.assertRaisesRegex(ValueError, 'query or complete producer'):
            m.align_common_baseline(policy, bad)

    def test_weight_audit_admits_only_full_three_way_domains_not_consumers(self):
        from myscripts.audit_frozen_manual_weights import compare_three_weight_domains
        policy = m.prepare_frozen_manual_policy(self.history())
        catalog = m.make_pipeline_catalog()['pipelines']
        values = [[1, 2, 1.0], [2, 3, 10000000000000.0]]
        result = compare_three_weight_domains(values, values, values, 2)
        report = {'status': 'passed', 'catalog_sha256': policy['catalog_sha256'], 'topology_qualified': True,
                  'source_unchanged': True, 'manual_performance_database_unchanged': True, 'engine_unchanged': True,
                  'expected_edges': 2, 'engine_digest': 'engine', 'source': 'source', 'source_snapshot_sha256': 'source-hash',
                  'manual_performance_database': 'manual', 'manual_snapshot_sha256': 'manual-hash',
                  'build_status_sha256': 'build-hash', 'pipelines': {}}
        for template, pipeline in catalog.items():
            report['pipelines'][template] = {**copy.deepcopy(result),
                'original_update_sha256': pipeline['producer']['original_update_sha256'],
                'normalized_source_sha256': pipeline['producer']['source_sha256'],
                'manual_export_rows': 2, 'reference_export_rows': 2, 'actual_set_export_rows': 2}
        attached = m.attach_weight_audit(policy, report)
        pipeline_requests = [r for r in attached['requests'] if r['pipeline_contract'] == 'full_request']
        self.assertTrue(all(r['weight_prerequisites_verified'] for r in pipeline_requests))
        self.assertTrue(all(r['prerequisites_verified'] is False for r in pipeline_requests))
        self.assertEqual(attached['weight_qualification']['consumer_result_status'], 'pending_exact_typed_result_equality_per_request')
        report['pipelines']['bi20']['actual_set_export_rows'] = 1
        with self.assertRaisesRegex(ValueError, 'source/domain'):
            m.attach_weight_audit(policy, report)
        changed = [[1, 2, 2.0], [2, 3, 10000000000000.0]]
        self.assertEqual(compare_three_weight_domains(values, values, changed, 2)['status'], 'failed')
        self.assertEqual(compare_three_weight_domains(values, values, values[:1], 2)['status'], 'failed')


_BASE = __import__('tests.unittest.test_manual_index_catalog', fromlist=['ManualRowExecutionTests']).ManualRowExecutionTests


class OriginalCarrierExecutionTests(_BASE):
    def compare_fixture(self, owner, commands, parameter_values, backend='unused'):
        catalog = manual.make_catalog()
        query = shared_workload({owner})['input']['queries'][0]
        policy = m.original_query_policy(query, catalog, manifest())
        required = manual.dependency_closure(catalog, policy['read_requires'])
        units = {c['id']: c for c in catalog['candidates']}
        setup = list(commands)
        declared = set()
        for cid in required:
            for ddl in units[cid]['schema_statements']:
                if ddl not in declared:
                    declared.add(ddl)
                    setup.append(ddl)
            setup.append(units[cid]['build_statement'])
        queries = []
        for i, values in enumerate(parameter_values):
            for arm in ('baseline', 'selected'):
                sql, _ = instantiate_query(policy[arm]['cypher'], {'parameter_types': query['parameter_types']}, values, owner, specialize=True)
                queries.append({'id': str(i) + ':' + arm, 'cypher': sql})
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            ip, op = folder / 'input.json', folder / 'output.json'
            ip.write_text(json.dumps({'commands': setup, 'queries': queries}))
            runner = manual.ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'
            result = subprocess.run([str(runner), str(ip), str(op)], capture_output=True, text=True,
                                    timeout=60, env=runner_environment())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = {q['id']: q for q in json.loads(op.read_text())['queries']}
            self.assertTrue(all(row['ok'] for row in rows.values()), rows)
            for i in range(len(parameter_values)):
                self.assertEqual(rows[str(i) + ':baseline']['rows'], rows[str(i) + ':selected']['rows'])
            return [rows[str(i) + ':baseline']['rows'] for i in range(len(parameter_values))]

    def test_bi5_and_bi6_reuse_manual_counts_for_changed_parameters_and_zero_rows(self):
        commands = [
            'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE TAG(id INT64,name STRING,PRIMARY KEY(id))',
            'CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON,FROM POST TO PERSON)',
            'CREATE REL TABLE LIKES(FROM PERSON TO COMMENT,FROM PERSON TO POST)',
            'CREATE REL TABLE HASTAG(FROM COMMENT TO TAG,FROM POST TO TAG)',
            'CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT,FROM COMMENT TO POST)',
            "CREATE (:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3}),(:POST {id:10}),(:POST {id:11}),(:COMMENT {id:20}),(:TAG {id:1,name:'hot'}),(:TAG {id:2,name:'cold'})",
            'MATCH(p:PERSON),(m:POST) WHERE p.id=1 CREATE(m)-[:HASCREATOR]->(p)',
            'MATCH(p:PERSON),(m:COMMENT) WHERE p.id=2 CREATE(m)-[:HASCREATOR]->(p)',
            'MATCH(t:TAG),(m:POST) WHERE t.id=1 CREATE(m)-[:HASTAG]->(t)',
            'MATCH(t:TAG),(m:COMMENT) WHERE t.id=2 CREATE(m)-[:HASTAG]->(t)',
            'MATCH(p:PERSON),(m:POST) WHERE p.id=2 AND m.id=10 CREATE(p)-[:LIKES]->(m)',
            'MATCH(p:PERSON),(m:COMMENT) WHERE p.id=3 CREATE(p)-[:LIKES]->(m)',
            'MATCH(c:COMMENT),(p:POST) WHERE p.id=10 CREATE(c)-[:REPLYOF]->(p)',
        ]
        for owner in ('bi5', 'bi6'):
            rows = self.compare_fixture(owner, commands, [{'tag': value} for value in ('hot', 'cold', 'missing')])
            self.assertTrue(rows[0])
            self.assertTrue(rows[1])
            self.assertEqual(rows[2], [])


del _BASE


if __name__ == '__main__':
    unittest.main()
