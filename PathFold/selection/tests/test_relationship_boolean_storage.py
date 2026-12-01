"""Physical state for ordinary computed BOOL values is independent of truth."""
import copy
import unittest

from myscripts.estimate_bi_index_costs import Statistics
from myscripts.export_index_fill_document import render_candidate
from myscripts.index_native_storage_model import maintenance_layout, storage_bytes


def candidate(source=None):
    return {
        'id': 'I-bool', 'definition_key': 'computed-bool', 'kind': 3,
        'source_query': source or
            'MATCH(a:Person)-[e:R]->(b:Target) RETURN a,b,e.score>0',
        'keys': ['a', 'b'],
        'nodes': [{'binding': 'a', 'labels': ['Person']},
                  {'binding': 'b', 'labels': ['Target']}],
        'columns': [{'kind': 0, 'type': 'BOOL'}],
        'storage': {'kind': 'derived_edge'},
    }


class RelationshipBooleanStorage(unittest.TestCase):
    def test_comparison_value_keeps_source_and_owns_one_private_int64(self):
        value = candidate()
        original = copy.deepcopy(value)
        layout = maintenance_layout(value)
        self.assertEqual(layout['route'], 'source_recompute_computed_boolean_value')
        self.assertEqual(layout['internal_columns'], [{'type': 'INT64', 'role': 'group_row_count'}])
        self.assertEqual(layout['maintenance_strategy'], 'source_query_recompute')
        self.assertIn('persisted source', layout['maintenance_cost_scope'])
        self.assertFalse(layout['uses_measured_storage'])
        branch, = render_candidate(value, {'Person': 'id', 'Target': 'id'})
        self.assertIsNone(branch['presence_column'])
        self.assertEqual(len(branch['value_columns']), 1)
        self.assertIn('e.score>0', branch['fill'])
        self.assertNotIn('DISTINCT', branch['fill'])
        self.assertEqual(value, original)

    def test_alias_case_boolean_operators_and_null_test_have_same_state(self):
        expressions = ['e.score>0', 'e.score>=0', 'e.score<>0',
                       'NOT (e.score<0)', 'e.score IS NULL',
                       '(e.score>0) XOR (a.id=b.id)',
                       'CASE WHEN e.score>0 THEN true ELSE false END']
        for expression in expressions:
            for source in (
                'MATCH(a:Person)-[e:R]->(b:Target) RETURN a,b,' + expression,
                'MATCH(a:Person)-[e:R]->(b:Target) WITH a,b,' + expression +
                    ' AS flag RETURN a,b,flag',
            ):
                with self.subTest(source=source):
                    self.assertEqual(maintenance_layout(candidate(source))['route'],
                                     'source_recompute_computed_boolean_value')
        grouped = candidate('MATCH(a:Person)-[e:R]->(b:Target) '
                            'WITH a,b,COUNT(*) AS n RETURN a,b,n>1')
        self.assertEqual(maintenance_layout(grouped)['route'],
                         'source_recompute_computed_boolean_value')

    def test_literal_presence_property_and_non_bool_routes_are_distinct(self):
        truth = candidate('MATCH(a:Person)-[:R]->(b:Target) RETURN a,b,true')
        self.assertEqual(maintenance_layout(truth)['route'], 'source_recompute_relationship_presence')
        prop = candidate('MATCH(a:Person)-[e:R]->(b:Target) RETURN a,b,e.flag')
        self.assertEqual(maintenance_layout(prop)['route'], 'source_recompute_property_projection')
        number = candidate('MATCH(a:Person)-[e:R]->(b:Target) RETURN a,b,e.score+1')
        number['columns'][0]['type'] = 'INT64'
        self.assertEqual(maintenance_layout(number)['internal_columns'], [])
        existing = candidate()
        existing['storage'] = {'kind': 'edge', 'relationship_type': 'R'}
        self.assertEqual(maintenance_layout(existing)['route'], 'source_recompute_computed_boolean_value')

    def test_all_boolean_outputs_share_one_row_state_without_presence_coercion(self):
        value = candidate('MATCH(a:Person)-[e:R]->(b:Target) '
                          'RETURN a,b,e.score>0,e.score<=0')
        value['columns'].append({'kind': 0, 'type': 'BOOL'})
        layout = maintenance_layout(value)
        self.assertEqual(len(layout['internal_columns']), 1)
        branch, = render_candidate(value, {'Person': 'id', 'Target': 'id'})
        self.assertIsNone(branch['presence_column'])
        self.assertEqual(len(branch['value_columns']), 2)

    def test_private_storage_is_charged_before_any_nonempty_measurement(self):
        value = candidate()
        layout = maintenance_layout(value)
        stats = Statistics({'vertex_type_statistics': [
            {'type_name': 'Person', 'count': 100}, {'type_name': 'Target', 'count': 200}],
            'edge_type_statistics': []})
        args = ('derived_edge', [['Person'], ['Target']], value['columns'], 1000, stats)
        before = storage_bytes(*args)
        after = storage_bytes(*args, internal_columns=layout['internal_columns'])
        self.assertGreater(after['estimated_bytes'], before['estimated_bytes'])
        self.assertGreater(after['components'][0]['internal_columns_bytes'], 0)
        self.assertEqual(layout['evidence'], 'native_binder_contract')


if __name__ == '__main__':
    unittest.main()
