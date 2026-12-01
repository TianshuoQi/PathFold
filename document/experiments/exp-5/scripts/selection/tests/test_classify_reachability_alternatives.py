import copy
import unittest

from selection.classify_reachability_alternatives import (
    aggregate_factors, carrier_scans, classify, count_factors, definitions, match_applications, source_automorphisms,
)


def fixture():
    body = 'MATCH (n0:A)-[e0:R]-(n1:B) '
    candidates, builds = [], {}
    for cid, keys, table, labels in [('forward', ['n0', 'n1'], 'F', ['A', 'B']),
                                     ('reverse', ['n1', 'n0'], 'V', ['B', 'A']),
                                     ('coarse', ['n0'], 'A', ['A'])]:
        query = body + 'RETURN ' + ','.join(keys) + ', COUNT(*) AS value_0'
        candidates.append(dict(id=cid, kind=1, keys=keys, predicates=[], source_query=query,
            nodes=[dict(binding='n0', labels=['A']), dict(binding='n1', labels=['B'])],
            columns=[dict(kind=1, distinct=False, type='INT64')],
            storage=dict(kind='vertex' if cid == 'coarse' else 'derived_edge', unique_key=True),
            validation=dict(source_binding='passed', semantic_proof='rule_checked_under_declared_contracts')))
        builds[cid] = dict(branches=[dict(target=table, labels=labels,
            value_columns=[cid + '_count'], fill='FILL target() FROM (' + query + ')')])
    use = dict(source='q/0/0', query_part_ref='q/0/0', candidate_ids=['forward', 'reverse'],
        reads=[dict(covered_relationships=[0], bindings={'_1_a': 'n0', '_2_b': 'n1'}),
               dict(covered_relationships=[1], bindings={'_1_a': 'n0', '_3_c': 'n1'})], remaining_relationships=[])
    enum = dict(candidates=candidates, uses=[use], query_parts={'q/0/0': dict(relationships=[dict(types=['R']), dict(types=['R'])])})
    plan = dict(evidence=dict(use_indices=[0]))
    logical = ('PROJECTION[count]\nAGGREGATE[Group By [], Aggregate [count, ]]\n'
               'PROJECTION[*(F.forward_count,F.forward_count)]\n'
               'EXTEND[a-FF,->b Cardinality: 1]\nEXTEND[c<-FF,-a Cardinality: 1]')
    record = dict(plan_id='p', query_id='q', query_names=['example'], requires=['forward', 'reverse'],
        consumed_views=['forward'], missing_views=['reverse'], artifacts='/probe',
        classification='production_combination_not_realized',
        combination_semantics=dict(status='proved_under_candidate_contracts'),
        output_contract_preserved=True, logical_plan=logical)
    row = dict(semantic_reads=[dict(kind='relationship', table='F')])
    return enum, builds, plan, record, row


class CarrierAlternativeClassificationTests(unittest.TestCase):
    def test_source_symmetry_requires_full_labels_edge_types_and_direction(self):
        nodes = [dict(binding='n0', labels=['A']), dict(binding='n1', labels=['B']),
                 dict(binding='n2', labels=['A'])]
        symmetric = 'MATCH (n0:A)-[e0:R]-(n1:B) MATCH (n1:B)-[e1:R]-(n2:A)'
        autos = source_automorphisms(symmetric, nodes)
        self.assertEqual(len(autos), 2)
        self.assertIn({'n0': 'n2', 'n1': 'n1', 'n2': 'n0'}, autos)
        self.assertEqual(len(source_automorphisms(symmetric.replace('e1:R', 'e1:S'), nodes)), 1)
        self.assertEqual(len(source_automorphisms(symmetric.replace(']-(n2', ']->(n2'), nodes)), 1)
        self.assertEqual(len(source_automorphisms(symmetric + ' WHERE n0.id>0', nodes)), 1)

    def check(self, mutate=None):
        enum, builds, plan, record, row = fixture()
        if mutate:
            mutate(enum, builds, plan, record, row)
        return classify(record, plan, enum, definitions(enum, builds), row)

    def test_opposite_carriers_have_same_key_family_and_node_rollup_has_same_source(self):
        enum, builds, *_ = fixture()
        catalog = definitions(enum, builds)
        self.assertEqual(catalog['forward']['key_family'], catalog['reverse']['key_family'])
        self.assertNotEqual(catalog['forward']['key_family'], catalog['coarse']['key_family'])
        self.assertEqual(catalog['forward']['source_family'], catalog['coarse']['source_family'])
        changed = copy.deepcopy(builds)
        changed['reverse']['branches'][0]['fill'] = changed['reverse']['branches'][0]['fill'].replace(':R', ':Other')
        self.assertNotIn('reverse', definitions(enum, changed))

    def test_zero_if_null_guard_counts_once_and_a_square_counts_twice(self):
        guarded = 'CASE WHEN IS_NULL(F.forward_count) THEN 0 ELSE F.forward_count'
        self.assertEqual(len(count_factors(guarded)), 1)
        self.assertEqual(len(count_factors('*(' + guarded + ',F.forward_count)')), 2)
        self.assertEqual(len(count_factors(guarded + ' END')), 1)
        with self.assertRaises(ValueError):
            count_factors('+(F.forward_count,F.forward_count)')

    def test_repeated_physical_aliases_remain_explicitly_ambiguous(self):
        result = self.check()
        self.assertEqual(result['classification'], 'closed_count_application_witness_with_ambiguous_aliases')
        self.assertEqual(result['observed_application_count'], 2)
        self.assertEqual(len(result['application_matching']), 2)
        self.assertEqual(result['semantic_equivalence'], 'unproved')
        self.assertEqual(result['carrier_alternatives']['reverse'][0]['kind'], 'same_complete_key_group')

    def test_single_physical_read_and_one_factor_do_not_prove_two_applications(self):
        def mutate(enum, builds, plan, record, row):
            record['logical_plan'] = record['logical_plan'].replace('*(F.forward_count,F.forward_count)', 'F.forward_count')
        result = self.check(mutate)
        self.assertEqual(result['classification'], 'application_binding_or_multiplicity_unproved')
        self.assertEqual(result['observed_application_count'], 1)

    def test_finer_key_rollup_is_distinct_from_same_key_carrier_substitution(self):
        def mutate(enum, builds, plan, record, row):
            enum['uses'][0]['candidate_ids'][1] = 'coarse'
            record['requires'][1] = 'coarse'
            record['missing_views'] = ['coarse']
        result = self.check(mutate)
        self.assertEqual(result['carrier_alternatives']['coarse'][0]['kind'], 'finer_key_count_rollup')
        self.assertIsNotNone(result['application_matching'])

    def test_wrong_endpoint_pair_cannot_supply_an_expected_source_application(self):
        def mutate(enum, builds, plan, record, row):
            record['logical_plan'] = record['logical_plan'].replace('EXTEND[c<-FF,-a', 'EXTEND[other<-FF,-a')
        self.assertEqual(self.check(mutate)['classification'], 'application_binding_or_multiplicity_unproved')

    def test_residual_edges_require_bound_identity_and_closed_plan_source_reads_fail(self):
        def residual(enum, builds, plan, record, row):
            enum['uses'][0]['remaining_relationships'] = [2]
            row['semantic_reads'].append(dict(kind='relationship', table='R'))
        self.assertEqual(self.check(residual)['classification'], 'residual_regions_require_bound_identity_proof')
        def unexpected(enum, builds, plan, record, row):
            row['semantic_reads'].append(dict(kind='relationship', table='R'))
        self.assertEqual(self.check(unexpected)['classification'], 'closed_plan_retains_original_source_labels')


if __name__ == '__main__':
    unittest.main()
