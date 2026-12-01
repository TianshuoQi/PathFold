import copy
import unittest

from selection.production_catalog_cost import schedule, with_observed_degree_statistics


def fixture():
    enumeration = {'input': {'queries': [{'id': 'q', 'cypher': 'MATCH(a:A)-[:R]->(b:B) RETURN count(*)',
                                         'parameter_types': {}}]}}
    prepared = {'jobs': [{'id': 'component', 'cypher': 'DO NOT SEND THIS EXPLICIT QUERY'}],
        'job_records': {'component': {'owner': 'q', 'requires': ['b', 'a']}},
        'pending_plans': [{'id': 'plan', 'query_id': 'q', 'requires': ['a', 'b'],
            'cost_scope': 'whole_query', 'evidence': {'components': [{'job_id': 'component', 'owner': 'q'}]}}]}
    return enumeration, prepared


class ProductionCatalogScheduleTests(unittest.TestCase):
    def test_original_query_and_exact_registered_subset_supply_every_cost(self):
        enumeration, prepared = fixture()
        before = copy.deepcopy((enumeration, prepared))
        queries, contexts, groups = schedule(enumeration, prepared)
        self.assertEqual(queries['q']['cypher'], enumeration['input']['queries'][0]['cypher'])
        self.assertNotIn(prepared['jobs'][0]['cypher'], str(queries))
        self.assertEqual(contexts, {'baseline:q': ((), 'q'), 'component': (('a', 'b'), 'q')})
        self.assertEqual(dict(groups), {(): {'q'}, ('a', 'b'): {'q'}})
        self.assertEqual((enumeration, prepared), before)

    def test_template_without_fixed_parameters_cannot_become_a_complete_cost(self):
        enumeration, prepared = fixture()
        enumeration['input']['queries'][0]['parameter_types'] = {'x': 'INT64'}
        with self.assertRaisesRegex(ValueError, 'parameter-free'):
            schedule(enumeration, prepared)

    def test_different_component_catalogs_cannot_share_one_implicit_cost(self):
        enumeration, prepared = fixture()
        prepared['pending_plans'][0]['requires'] = ['a']
        with self.assertRaisesRegex(ValueError, 'exact required index set'):
            schedule(enumeration, prepared)

    def test_partial_and_cross_owner_components_cannot_enter_complete_selection(self):
        for mutation in ('scope', 'owner', 'components'):
            enumeration, prepared = fixture()
            plan = prepared['pending_plans'][0]
            if mutation == 'scope':
                plan['cost_scope'] = 'partial'
            elif mutation == 'owner':
                plan['evidence']['components'][0]['owner'] = 'other'
            else:
                plan['evidence']['components'].append(copy.deepcopy(plan['evidence']['components'][0]))
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, 'one complete component'):
                schedule(enumeration, prepared)


class SharedDegreeStatisticsTests(unittest.TestCase):
    def fixture(self):
        source = {'vertex_type_statistics': [{'type_name': 'A', 'count': 3}],
                  'edge_type_statistics': [{'type_name': 'R', 'vertex_type_pair_statistics': [
                      {'source_vertex': 'A', 'destination_vertex': 'A', 'count': 2}]}],
                  'degree_statistics': {'version': 1, 'scope': 'visible_typed_directed_endpoint_degrees',
                      'complete': False, 'endpoints': [{'relationship': 'R', 'source_vertex': 'A',
                      'destination_vertex': 'A', 'direction': 'OUT', 'vertex_count': 3, 'edge_count': 2,
                      'nonzero_vertex_count': 1}], 'pairs': []}}
        virtual = copy.deepcopy(source)
        del virtual['degree_statistics']
        virtual['edge_type_statistics'].append({'type_name': 'virtual', 'vertex_type_pair_statistics': [
            {'source_vertex': 'A', 'destination_vertex': 'A', 'count': 123}]})
        return source, virtual

    def test_new_observations_preserve_virtual_counts_and_partial_coverage(self):
        source, virtual = self.fixture()
        previous = copy.deepcopy(virtual)
        merged = with_observed_degree_statistics(virtual, source)
        self.assertEqual(virtual, previous)
        self.assertEqual(merged['edge_type_statistics'], virtual['edge_type_statistics'])
        self.assertEqual(merged['degree_statistics'], source['degree_statistics'])
        self.assertFalse(merged['degree_statistics']['complete'])
        self.assertFalse(merged['degree_statistics_provenance']['query_latencies_used'])

    def test_removed_base_relation_cannot_be_hidden_by_virtual_catalog(self):
        source, virtual = self.fixture()
        changed = copy.deepcopy(source)
        changed['edge_type_statistics'] = []
        changed['degree_statistics']['endpoints'] = []
        with self.assertRaisesRegex(ValueError, 'base relation set'):
            with_observed_degree_statistics(virtual, changed, base_reference=source)

    def test_pair_uniqueness_observations_pass_through_without_inventing_missing(self):
        for distinct in (None, 1, 2):
            source, virtual = self.fixture()
            source['degree_statistics']['distinct_pair_count_complete'] = distinct is not None
            if distinct is not None:
                source['degree_statistics']['endpoints'][0]['distinct_endpoint_pair_count'] = distinct
            with self.subTest(distinct=distinct):
                merged = with_observed_degree_statistics(virtual, source, base_reference=source)
                endpoint = merged['degree_statistics']['endpoints'][0]
                if distinct is None:
                    self.assertNotIn('distinct_endpoint_pair_count', endpoint)
                else:
                    self.assertEqual(endpoint['distinct_endpoint_pair_count'], distinct)
                self.assertEqual(merged['degree_statistics'], source['degree_statistics'])
                self.assertEqual(merged['edge_type_statistics'], virtual['edge_type_statistics'])

    def test_changed_source_or_invalid_endpoint_cannot_enter_frozen_pool(self):
        for change in ('count', 'endpoint', 'missing'):
            source, virtual = self.fixture()
            if change == 'count': source['vertex_type_statistics'][0]['count'] += 1
            elif change == 'endpoint': source['degree_statistics']['endpoints'][0]['edge_count'] += 1
            else: del source['degree_statistics']
            with self.subTest(change=change), self.assertRaises(ValueError):
                with_observed_degree_statistics(virtual, source)


if __name__ == '__main__':
    unittest.main()
