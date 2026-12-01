"""Price the private state used by executable Boolean-only REL FILLs."""
import unittest

from myscripts.estimate_bi_index_costs import Statistics
from myscripts.export_index_fill_document import render_candidate
from myscripts.index_native_storage_model import maintenance_layout, storage_bytes


def candidate():
    return {
        'id': 'I-filter', 'definition_key': 'temporal-filter', 'kind': 3,
        'source_query': 'MATCH (a:Person)-[e:K]-(b:Person) '
                        "WHERE e.created >= CAST('2011-02-21','TIMESTAMP') "
                        'RETURN DISTINCT a,b',
        'keys': ['a', 'b'],
        'nodes': [{'binding': 'a', 'labels': ['Person']},
                  {'binding': 'b', 'labels': ['Person']}],
        'columns': [],
        'storage': {'kind': 'edge', 'relationship_type': 'K'},
    }


class RelationshipPresenceStorage(unittest.TestCase):
    def test_public_boolean_only_relation_owns_one_private_int64(self):
        value = candidate()
        layout = maintenance_layout(value)
        self.assertEqual(layout['route'], 'source_recompute_relationship_presence')
        self.assertEqual(layout['internal_columns'], [{'type': 'INT64', 'role': 'group_row_count'}])
        self.assertEqual(layout['maintenance_strategy'], 'source_query_recompute')
        self.assertFalse(layout['uses_measured_storage'])
        branch, = render_candidate(value, {'Person': 'id'})
        self.assertEqual(branch['value_columns'], [])
        self.assertTrue(branch['presence_column'])
        self.assertIn('RETURN DISTINCT', branch['fill'])
        self.assertIn(', true', branch['fill'])
        statistics = Statistics({'vertex_type_statistics': [{'type_name': 'Person', 'count': 100}],
            'edge_type_statistics': [{'type_name': 'K', 'vertex_type_pair_statistics': [
                {'source_vertex': 'Person', 'destination_vertex': 'Person', 'count': 10000}]}]})
        schema = {'schema': {'edge_types': [{'type_name': 'K', 'properties': [
            {'property_name': 'created', 'property_type': {'temporal': {'timestamp': ''}}}],
            'vertex_type_pair_relations': [{'source_vertex': 'Person', 'destination_vertex': 'Person',
                                           'relation': 'MANY_TO_MANY'}]}]}}
        without = storage_bytes('edge', [['Person'], ['Person']], [], 10000, statistics,
                                presence=True, relationship='K', schema=schema)
        with_state = storage_bytes('edge', [['Person'], ['Person']], [], 10000, statistics,
                                   presence=True, relationship='K', schema=schema,
                                   internal_columns=layout['internal_columns'])
        self.assertGreater(with_state['estimated_bytes'], without['estimated_bytes'])
        self.assertGreater(with_state['components'][0]['internal_columns_bytes'], 0)

    def test_empty_derived_edges_and_node_routes_do_not_gain_rel_presence_state(self):
        value = candidate()
        value['storage']['kind'] = 'derived_edge'
        self.assertEqual(maintenance_layout(value)['internal_columns'], [])
        value['storage']['kind'] = 'vertex'
        value['keys'] = ['a']
        value['source_query'] = 'MATCH (a:Person)-[:K]->(b:Person) RETURN a'
        self.assertEqual(maintenance_layout(value)['internal_columns'], [])

    def test_explicit_true_value_and_aliases_use_same_binder_state(self):
        for source in ('MATCH (a:Person)-[:K]->(b:Person) RETURN DISTINCT a,b,true',
                       'MATCH (a:Person)-[:K]->(b:Person) WITH DISTINCT a,b,true AS p RETURN a,b,p'):
            with self.subTest(source=source):
                value = candidate()
                value.update(source_query=source, columns=[{'kind': 5, 'type': 'BOOL'}])
                value['storage']['kind'] = 'derived_edge'
                self.assertEqual(maintenance_layout(value)['route'], 'source_recompute_relationship_presence')
                self.assertEqual(len(maintenance_layout(value)['internal_columns']), 1)

    def test_value_plus_presence_keeps_existing_nonliteral_route(self):
        value = candidate()
        value['source_query'] = 'MATCH (a:Person)-[:K]->(b:Person) RETURN DISTINCT a,b,b.id'
        value['columns'] = [{'kind': 5, 'type': 'INT64'}]
        self.assertEqual(maintenance_layout(value)['internal_columns'], [])


if __name__ == '__main__':
    unittest.main()
