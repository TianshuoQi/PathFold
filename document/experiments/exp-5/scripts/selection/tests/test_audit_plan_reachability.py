import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from selection.audit_plan_reachability import check_combination, classify, probe_catalog


def fixture():
    aggregate = dict(kind=5, name='COUNT', children=[], distinct=False, type='INT64')
    nodes = [dict(binding=name, labels=[label]) for name, label in [('a', 'A'), ('b', 'B'), ('c', 'C')]]
    candidates = []
    reads = []
    for cid, hidden, label, edge in [('left', 'a', 'A', 0), ('right', 'c', 'C', 1)]:
        candidates.append(dict(id=cid, enumerated_candidate_id=cid, kind=1, keys=['n0'], predicates=[],
            nodes=[dict(binding='n0', labels=['B']), dict(binding='n1', labels=[label])],
            columns=[dict(kind=1, distinct=False, type='INT64')],
            storage=dict(kind='vertex', unique_key=True),
            validation=dict(source_binding='passed', semantic_proof='rule_checked_under_declared_contracts')))
        reads.append(dict(bindings={'b': 'n0', hidden: 'n1'}, covered_relationships=[edge]))
    part = dict(nodes=nodes, relationships=[dict(source=0, destination=1, path_semantics='WALK'),
        dict(source=1, destination=2, path_semantics='WALK')], clauses=[{}], aggregates=[aggregate], outputs=[aggregate])
    use = dict(source='q/0/0', query_part_ref='q/0/0', candidate_ids=['left', 'right'],
               reads=reads, remaining_relationships=[], scope='local', singleton_empty_input=True)
    enumeration = dict(candidates=candidates, uses=[use], query_parts={'q/0/0': part})
    plan = dict(id='p', query_id='q', requires=['left', 'right'], explicit_views=['left', 'right'],
                read_use_count=2, semantic_check='passed', evidence=dict(use_indices=[0]))
    return enumeration, plan


def output(consumed=('left', 'right')):
    columns = [dict(name='count', type='INT64')]
    reads = {cid: dict(table='B', property=cid, kind='property') for cid in ['left', 'right']}
    return dict(compile_only=True, executes_queries=False, executes_fills=False, opens_database=False,
        contract_source='GResultSchema_alias_contract', discovery_input='original_query_and_registered_fill_catalog',
        candidates=[dict(id=cid, registered=True, physical_reads=[read]) for cid, read in reads.items()],
        queries=[dict(id='q', planned=True, output_contract_preserved=True, columns=columns,
            baseline_columns=copy.deepcopy(columns), candidate_ids=list(consumed),
            introduced_reads=[reads[cid] for cid in consumed], logical_plan='real bound plan')])


class PlanReachabilityAuditTest(unittest.TestCase):
    def classify(self, result=None, plan=None):
        enumeration, default = fixture()
        plan = plan or default
        return classify(plan, check_combination(plan, enumeration), result or output(),
                        dict(id='q'), [dict(name='count', type='INT64')])

    def test_disjoint_regions_sharing_only_anchor_have_conditional_proof(self):
        enumeration, plan = fixture()
        proof = check_combination(plan, enumeration)
        self.assertEqual(proof['status'], 'proved_under_candidate_contracts')
        self.assertEqual(proof['applications'][0]['hidden_bindings'], ['a'])
        self.assertFalse(proof['validates_production_expression_equivalence'])

    def test_overlap_and_hidden_join_identity_are_invalid(self):
        enumeration, plan = fixture()
        enumeration['uses'][0]['reads'][1]['covered_relationships'] = [0]
        self.assertEqual(check_combination(plan, enumeration)['status'], 'invalid')
        enumeration, plan = fixture()
        enumeration['candidates'][0]['keys'] = ['n1']
        proof = check_combination(plan, enumeration)
        self.assertEqual(proof['status'], 'invalid')
        self.assertTrue(any('surviving join identities' in reason for reason in proof['reasons']))

    def test_optional_remains_unproved_not_invalid(self):
        enumeration, plan = fixture()
        enumeration['query_parts']['q/0/0']['clauses'][0]['optional'] = True
        self.assertEqual(check_combination(plan, enumeration)['status'], 'unproved')

    def test_one_candidate_witness_does_not_certify_combination(self):
        record = self.classify(output(('left',)))
        self.assertEqual(record['classification'], 'production_combination_not_realized')
        self.assertEqual(record['missing_views'], ['right'])
        self.assertFalse(record['production_target_set_reached'])
        self.assertEqual(record['alternative_equivalence'], 'unproved')

    def test_candidate_flags_without_owned_new_read_cannot_certify(self):
        result = output()
        result['queries'][0]['introduced_reads'] = [dict(table='B', kind='property', property='unrelated')]
        record = self.classify(result)
        self.assertEqual(record['consumed_views'], [])
        self.assertFalse(record['production_target_set_reached'])

    def test_read_set_evidence_does_not_prove_exact_plan_or_semantics(self):
        record = self.classify()
        self.assertEqual(record['classification'], 'required_physical_read_set_witness')
        self.assertTrue(record['production_target_set_reached'])
        self.assertEqual(record['exact_application_plan'], 'unproved')
        self.assertEqual(record['execution_equivalence'], 'not_checked')

    def test_repeated_index_read_remains_unproved_after_one_owned_read(self):
        enumeration, plan = fixture()
        enumeration['candidates'] = enumeration['candidates'][:1]
        enumeration['query_parts']['q/0/0']['nodes'][2]['labels'] = ['A']
        enumeration['uses'][0]['candidate_ids'] = ['left', 'left']
        plan.update(requires=['left'], explicit_views=['left'])
        result = output(('left',))
        result['candidates'] = result['candidates'][:1]
        record = classify(plan, check_combination(plan, enumeration), result, dict(id='q'),
                          [dict(name='count', type='INT64')])
        self.assertTrue(record['production_target_set_reached'])
        self.assertTrue(record['repeated_physical_application'])
        self.assertEqual(record['exact_application_plan'], 'unproved')

    def test_preserved_probe_columns_must_also_equal_frozen_baseline(self):
        result = output()
        for key in ('columns', 'baseline_columns'):
            result['queries'][0][key] = [dict(name='count', type='DOUBLE')]
        self.assertEqual(self.classify(result)['classification'], 'output_contract_failure')

    def test_registration_failure_is_retained(self):
        result = output()
        result['candidates'][1].update(registered=False, error='unsupported definition')
        record = self.classify(result)
        self.assertEqual(record['classification'], 'registration_unproved')
        self.assertEqual(record['failed_registrations'], ['right'])

    def test_engine_input_contains_no_usage_bindings_or_rendered_plan(self):
        enumeration, plan = fixture()
        calls = []
        def catalog(schema, candidate, build):
            return schema, dict(id=candidate['id'], fills=['FILL ' + candidate['id']],
                                properties=[dict(table='B', property=candidate['id'])], relations=[])
        def execute(command, **kwargs):
            request = json.loads(Path(command[command.index('--input') + 1]).read_text())
            calls.append(request)
            Path(command[command.index('--output') + 1]).write_text(json.dumps(output()))
            return type('Done', (), {'returncode': 0})()
        with tempfile.TemporaryDirectory() as directory, \
                patch('selection.audit_plan_reachability.candidate_catalog', catalog), \
                patch('selection.audit_plan_reachability.subprocess.run', execute):
            result = probe_catalog(Path(directory), ('left', 'right'), ['q'],
                {c['id']: c for c in enumeration['candidates']}, dict(left={}, right={}),
                dict(q=dict(id='q', cypher='MATCH (b:B) RETURN count(*) AS count', parameter_types={},
                            forbidden_rendered_query='DO_NOT_FORWARD')),
                {}, Path('/probe'), {}, 10)
        self.assertNotIn('error', result)
        self.assertEqual(set(calls[0]), {'candidates', 'queries'})
        self.assertEqual(set(calls[0]['queries'][0]), {'id', 'cypher', 'parameter_types'})
        self.assertNotIn('DO_NOT_FORWARD', json.dumps(calls))


if __name__ == '__main__':
    unittest.main()
