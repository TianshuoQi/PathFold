"""Regression cases for mixed joins, typed edges and parameter-conditioned reads."""
import copy
import itertools
import operator
import unittest

from myscripts.estimate_bi_index_costs import Statistics, estimate_plan
from myscripts.index_native_storage_model import storage_bytes
from myscripts.index_statistics_cost_model import COST_MODEL_VERSION
from tests.unittest.test_estimate_bi_index_costs import node, plan


def statistics():
    return Statistics({'vertex_type_statistics':[{'type_name':k,'count':n} for k,n in [('P',10),('Q',100),('L',5)]],
        'edge_type_statistics':[{'type_name':'R','vertex_type_pair_statistics':[
            {'source_vertex':'P','destination_vertex':'L','count':10},
            {'source_vertex':'Q','destination_vertex':'L','count':1000}]}],
        'selection_statistics':{'version':1,'query_parameters':{'request':{'low':10,'high':20,'name':'rare'}},
            'properties':{'P':{'id':{'count':10,'ndv':10,'nulls':0},'name':{'count':10,'ndv':2,'nulls':0,'values':{'rare':1,'common':9}}},
                          'Q':{'x':{'count':100,'ndv':100,'min':0,'max':100,'nulls':0}}}}})


class StatisticsModelTests(unittest.TestCase):
    def property_statistics(self, properties, count=100):
        return Statistics({'vertex_type_statistics': [{'type_name': 'P', 'count': count}],
                           'edge_type_statistics': [], 'selection_statistics': {
                               'version': 1, 'properties': {'P': properties}}})

    def filtered(self, stats, *predicates, group=None):
        tree = node('SCAN_NODE_TABLE', stats.vertices['P'], expression='p._ID')
        for predicate in predicates:
            tree = node('FILTER', stats.vertices['P'], tree, expression=predicate)
        if group is not None:
            tree = node('AGGREGATE', stats.vertices['P'], tree,
                        expression='Group By [' + group + '], Aggregate [n, ]')
        return estimate_plan(plan(tree), 'MATCH(p:P) RETURN p', stats)

    def test_single_point_ranges_use_strict_and_inclusive_boundaries(self):
        stats = self.property_statistics({'x': {'count': 100, 'ndv': 1,
                                                 'nulls': 0, 'min': 10, 'max': 10}})
        for predicate, expected in [('GREATER_THAN(p.x,5)', 100),
                                    ('LESS_THAN(p.x,20)', 100),
                                    ('GREATER_THAN_EQUALS(p.x,10)', 100),
                                    ('LESS_THAN_EQUALS(p.x,10)', 100),
                                    ('GREATER_THAN(p.x,10)', 0),
                                    ('LESS_THAN(p.x,10)', 0)]:
            with self.subTest(predicate=predicate):
                self.assertEqual(self.filtered(stats, predicate)['rows'], expected)

    def test_not_equals_excludes_null_and_conditions_on_previous_filters(self):
        stats = self.property_statistics({'name': {'count': 100, 'ndv': 2, 'nulls': 90,
                                                    'values': {'rare': 1, 'common': 9}}})
        for predicates in [("NOT_EQUALS(p.name,'rare')",),
                           ('IS_NOT_NULL(p.name)', "NOT_EQUALS(p.name,'rare')"),
                           ("NOT_EQUALS(p.name,'rare')", 'IS_NOT_NULL(p.name)'),
                           ("NOT_EQUALS(p.name,'rare')", "NOT_EQUALS('rare',p.name)")]:
            with self.subTest(predicates=predicates):
                self.assertEqual(self.filtered(stats, *predicates)['rows'], 9)
        self.assertEqual(self.filtered(stats, "NOT_EQUALS(p.name,'rare')",
                                       "NOT_EQUALS(p.name,'common')")['rows'], 0)

    def test_ndv_fallback_is_null_aware_and_does_not_double_condition(self):
        stats = self.property_statistics({'x': {'count': 100, 'ndv': 2, 'nulls': 90}})
        self.assertEqual(self.filtered(stats, 'NOT_EQUALS(p.x,1)')['rows'], 5)
        self.assertEqual(self.filtered(stats, 'IS_NOT_NULL(p.x)',
                                       'NOT_EQUALS(p.x,1)')['rows'], 5)

    def test_range_intersection_preserves_null_condition_and_empty_sets(self):
        stats = self.property_statistics({'x': {'count': 100, 'ndv': 10, 'nulls': 50,
                                                 'min': 0, 'max': 100}})
        for predicates in [('GREATER_THAN(p.x,20)', 'LESS_THAN(p.x,40)'),
                           ('IS_NOT_NULL(p.x)', 'GREATER_THAN(p.x,20)', 'LESS_THAN(p.x,40)'),
                           ('LESS_THAN(p.x,40)', 'GREATER_THAN(p.x,20)', 'IS_NOT_NULL(p.x)')]:
            self.assertEqual(self.filtered(stats, *predicates)['rows'], 10)
        self.assertEqual(self.filtered(stats, 'GREATER_THAN(p.x,50)',
                                       'LESS_THAN_EQUALS(p.x,50)', 'IS_NOT_NULL(p.x)')['rows'], 0)

    def test_finite_ndv_range_prior_keeps_inclusive_point_and_endpoint_mass(self):
        stats = self.property_statistics({'x': {'count': 100, 'ndv': 10, 'nulls': 0,
                                                 'min': 0, 'max': 100}})
        for point in (0, 50, 100):
            result = self.filtered(stats, f'GREATER_THAN_EQUALS(p.x,{point})',
                                   f'LESS_THAN_EQUALS(p.x,{point})')
            self.assertEqual(result['rows'], 10)
            self.assertIn('uniform_range:p.x', result['statistical_priors'])
        for predicate, expected in [('GREATER_THAN(p.x,0)', 90),
                                    ('GREATER_THAN_EQUALS(p.x,0)', 100),
                                    ('LESS_THAN(p.x,100)', 90),
                                    ('LESS_THAN_EQUALS(p.x,100)', 100),
                                    ('LESS_THAN(p.x,0)', 0), ('GREATER_THAN(p.x,100)', 0)]:
            self.assertEqual(self.filtered(stats, predicate)['rows'], expected)

    def test_null_scalar_is_not_an_unknown_expression(self):
        stats = self.property_statistics({'x': {'count': 100, 'ndv': 10, 'nulls': 0}})
        stats.parameter_values = {'empty': None}
        for op in ('EQUALS', 'NOT_EQUALS', 'LESS_THAN', 'GREATER_THAN_EQUALS'):
            for value in ('NULL', '$empty', 'CAST(NULL,INT64)'):
                self.assertEqual(self.filtered(stats, f'{op}(p.x,{value})')['rows'], 0)
        unknown = self.filtered(stats, 'EQUALS(p.x,$missing)', group='p.x, ')
        self.assertEqual(unknown['rows'], 10)
        self.assertTrue(unknown['unknown_statistics'])

    def test_all_null_comparisons_and_aggregate_empty_input(self):
        stats = self.property_statistics({'x': {'count': 100, 'ndv': 0, 'nulls': 100}})
        for predicate in ('EQUALS(p.x,1)', 'NOT_EQUALS(p.x,1)', 'GREATER_THAN(p.x,1)',
                          'EQUALS(p.x,p.x)', 'IS_NOT_NULL(p.x)'):
            self.assertEqual(self.filtered(stats, predicate)['rows'], 0)
        self.assertEqual(self.filtered(stats, 'IS_NULL(p.x)')['rows'], 100)
        self.assertEqual(self.filtered(stats, 'NOT_EQUALS(p.x,1)', group='p.x, ')['rows'], 0)
        self.assertEqual(self.filtered(stats, 'NOT_EQUALS(p.x,1)', group='')['rows'], 1)

    def test_column_equality_is_symmetric_and_preserves_multiple_groups(self):
        stats = self.property_statistics({name: {'count': 1000, 'ndv': 10, 'nulls': 0}
                                          for name in ('x', 'y')}, count=1000)
        forward = self.filtered(stats, 'EQUALS(p.x,p.y)', group='p.x, ')
        reverse = self.filtered(stats, 'EQUALS(p.y,p.x)', group='p.x, ')
        self.assertEqual((forward['rows'], forward['work']), (reverse['rows'], reverse['work']))
        self.assertEqual(forward['rows'], 10)
        self.assertEqual(self.filtered(stats, 'EQUALS(p.x,p.y)',
                                       'EQUALS(p.y,p.x)', group='p.x, p.y, ')['rows'], 10)
        self.assertEqual(self.filtered(stats, 'EQUALS(p.x,p.y)',
                                       'EQUALS(p.y,1)', group='p.x, p.y, ')['rows'], 1)

    def test_self_comparison_only_removes_nulls(self):
        stats = self.property_statistics({'x': {'count': 100, 'ndv': 2, 'nulls': 90}})
        self.assertEqual(self.filtered(stats, 'EQUALS(p.x,p.x)')['rows'], 10)
        self.assertEqual(self.filtered(stats, 'NOT_EQUALS(p.x,p.x)')['rows'], 0)

    def test_integer_boundaries_above_double_precision_are_exact(self):
        value = 2**63 - 2
        stats = self.property_statistics({'x': {'count': 100, 'ndv': 1, 'nulls': 0,
                                                 'min': value, 'max': value}})
        self.assertEqual(self.filtered(stats, f'GREATER_THAN(p.x,{value - 1})')['rows'], 100)
        self.assertEqual(self.filtered(stats, f'LESS_THAN(p.x,{value + 1})')['rows'], 100)
        self.assertEqual(self.filtered(stats, f'EQUALS(p.x,{value + 1})')['rows'], 0)

    def test_typed_frequency_values_and_numeric_literals(self):
        for kind, values, expression, expected in [
            ('INT64', {'1': 10, '9007199254740993': 90}, '1', 10),
            ('INT64', {'1': 10, '9007199254740993': 90}, '9007199254740993', 90),
            ('BOOL', {'True': 10, 'False': 90}, 'true', 10),
            ('STRING', {'1': 10, 'other': 90}, "'1'", 10)]:
            stats = self.property_statistics({'x': {'count': 100, 'ndv': 2, 'nulls': 0,
                                                     'type': kind, 'values': values}})
            self.assertEqual(self.filtered(stats, f'EQUALS(p.x,{expression})')['rows'], expected)

    def test_filter_chains_match_independent_enumeration_of_nullable_values(self):
        values = [None] * 6 + [-2] * 2 + [0] * 3 + [1] * 4 + [3] * 5
        stats = self.property_statistics({'x': {'count': len(values), 'ndv': 4, 'nulls': 6,
                                                 'type': 'INT64', 'values': {'-2': 2, '0': 3, '1': 4, '3': 5}}},
                                         count=len(values))
        predicates = [('IS_NOT_NULL(p.x)', lambda x: x is not None),
                      ('IS_NULL(p.x)', lambda x: x is None)]
        for name, compare in [('EQUALS', operator.eq), ('NOT_EQUALS', operator.ne),
                              ('LESS_THAN', operator.lt), ('GREATER_THAN_EQUALS', operator.ge)]:
            for limit in (0, 1):
                predicates.append((f'{name}(p.x,{limit})',
                                   lambda x, c=compare, v=limit: x is not None and c(x, v)))
        for first, second in itertools.product(predicates, repeat=2):
            selected = [value for value in values if first[1](value) and second[1](value)]
            with self.subTest(predicates=(first[0], second[0])):
                self.assertEqual(self.filtered(stats, first[0], second[0])['rows'], len(selected))
                self.assertEqual(self.filtered(stats, first[0], second[0], group='p.x, ')['rows'],
                                 len(set(selected)))

    def test_equality_class_retains_constant_and_conflicting_constraints(self):
        stats = self.property_statistics({name: {'count': 1000, 'ndv': 10, 'nulls': 0}
                                          for name in ('x', 'y')}, count=1000)
        self.assertEqual(self.filtered(stats, 'EQUALS(p.x,p.y)', 'EQUALS(p.y,1)',
                                       'EQUALS(p.x,2)')['rows'], 0)
        self.assertEqual(self.filtered(stats, 'EQUALS(p.x,p.y)', 'EQUALS(p.y,1)',
                                       'EQUALS(p.x,1)')['rows'], 10)

    def test_timestamp_millisecond_boundaries_preserve_subsecond_precision(self):
        point = 1577836800001
        stats = self.property_statistics({'x': {'count': 100, 'ndv': 1, 'nulls': 0,
                                                 'min': point, 'max': point,
                                                 'time_unit': 'epoch_milliseconds'}})
        self.assertEqual(self.filtered(stats, "GREATER_THAN(p.x,CAST(2020-01-01T00:00:00.000Z,TIMESTAMP))")['rows'], 100)
        self.assertEqual(self.filtered(stats, "LESS_THAN(p.x,CAST(2020-01-01T00:00:00.001Z,TIMESTAMP))")['rows'], 0)

    def test_cast_of_unknown_property_does_not_invent_a_literal(self):
        stats = self.property_statistics({'name': {'count': 100, 'ndv': 10, 'nulls': 0}})
        result = self.filtered(stats, 'EQUALS(p.name,CAST(p.other,STRING))', group='p.name, ')
        self.assertEqual(result['rows'], 10)
        self.assertTrue(result['unknown_statistics'])

    def test_group_ndv_is_bounded_by_estimated_input_instead_of_raw_output(self):
        stats = self.property_statistics({'x': {'count': 100, 'ndv': 10, 'nulls': 0}})
        grouped = node('AGGREGATE', 1, node('SCAN_NODE_TABLE', 100, expression='p._ID'),
                       expression='Group By [p.x, ], Aggregate [n, ]')
        self.assertEqual(estimate_plan(plan(grouped), 'MATCH(p:P) RETURN p.x,count(*) AS n', stats)['rows'], 10)

    def test_outer_join_right_constraints_do_not_restrict_preserved_binding(self):
        stats = self.property_statistics({'id': {'count': 100, 'ndv': 100, 'nulls': 0}})
        left = node('SCAN_NODE_TABLE', 100, expression='p._ID')
        right = node('FILTER', 1, node('SCAN_NODE_TABLE', 100, expression='p._ID'),
                     expression='EQUALS(p.id,1)')
        joined = node('HASH_JOIN', 100, left, right,
                      expression='Join Type: LEFT, Join Conditions: p._ID=p._ID')
        grouped = node('AGGREGATE', 100, joined,
                       expression='Group By [p.id, ], Aggregate [n, ]')
        self.assertEqual(estimate_plan(plan(grouped), 'MATCH(p:P) RETURN p.id,count(*) AS n', stats)['rows'], 100)

    def test_outer_join_nullable_side_keeps_null_as_a_distinct_group(self):
        for right_filter, expected in [('EQUALS(q.x,1)', 2), ('EQUALS(q.x,NULL)', 1)]:
            left = node('SCAN_NODE_TABLE', 10, expression='p._ID')
            right = node('FILTER', 1, node('SCAN_NODE_TABLE', 100, expression='q._ID'),
                         expression=right_filter)
            joined = node('HASH_JOIN', 10, left, right,
                          expression='Join Type: LEFT, Join Conditions: p._ID=q._ID')
            grouped = node('AGGREGATE', 10, joined,
                           expression='Group By [q.x, ], Aggregate [n, ]')
            self.assertEqual(estimate_plan(plan(grouped), 'MATCH(p:P),(q:Q) RETURN q.x,count(*) AS n',
                                           statistics())['rows'], expected)

    def test_cost_version_is_independent_of_statistics_schema(self):
        result = self.filtered(statistics(), 'IS_NOT_NULL(p.name)')
        self.assertEqual(result['model_version'], COST_MODEL_VERSION)
        self.assertEqual(result['cost_model'], COST_MODEL_VERSION)
        self.assertEqual(result['cost_unit'], 'estimated_row_work')

    def test_pushed_duplicate_predicates_keep_scan_work(self):
        tree = node('SCAN_NODE_TABLE', 10, expression=
                    'p._ID Predicates: AND(EQUALS(p.name,rare),EQUALS(p.name,rare)) Cardinality: 10')
        result = estimate_plan(plan(tree), 'MATCH(p:P) WHERE p.name=$name RETURN p', statistics().for_query('request'))
        self.assertEqual(result['rows'], 1)
        self.assertGreaterEqual(result['work'], 20)

    def test_internal_join_names_use_bound_graph_ndvs(self):
        tree = node('HASH_JOIN', 10**9, node('SCAN_NODE_TABLE', 10, expression='p._ID'),
                    node('SCAN_NODE_TABLE', 10, expression='p._ID'),
                    expression='Join Type: INNER, Join Conditions: _4_p=_4_p')
        self.assertEqual(estimate_plan(plan(tree), 'MATCH(p:P) RETURN p', statistics())['rows'], 10)

    def test_fused_top_k_preserves_limit(self):
        tree = node('ORDER_BY', 100, node('SCAN_NODE_TABLE', 100, expression='q._ID'),
                    expression='q.x SKIP 5 LIMIT 7')
        self.assertEqual(estimate_plan(plan(tree), 'MATCH(q:Q) RETURN q.x ORDER BY q.x SKIP 5 LIMIT 7', statistics())['rows'], 7)

    def test_expression_scan_uses_outer_rows_before_distinct(self):
        right = node('DISTINCT', 1, node('EXPRESSIONS_SCAN', 1, expression='p._ID'), expression='_4_p')
        tree = node('HASH_JOIN', 1, node('SCAN_NODE_TABLE', 10, expression='p._ID'), right,
                    expression='Join Type: INNER, Join Conditions: _4_p=_4_p, PreQuery')
        self.assertEqual(estimate_plan(plan(tree), 'MATCH(p:P) RETURN p', statistics())['rows'], 10)

    def test_intersection_expands_each_bound_input(self):
        left = node('CROSS_PRODUCT', 1000, node('SCAN_NODE_TABLE', 10, expression='p._ID'),
                    node('SCAN_NODE_TABLE', 100, expression='q._ID'))
        one = node('EXTEND', 10, node('SCAN_NODE_TABLE', 10, expression='p._ID'),
                   expression='p-R_P_L,->l Cardinality: 10')
        two = node('EXTEND', 1000, node('SCAN_NODE_TABLE', 100, expression='q._ID'),
                   expression='q-R_Q_L,->l Cardinality: 1000')
        tree = node('INTERSECT', 1, left, one, two, expression='l._ID Cardinality: 1')
        result = estimate_plan(plan(tree), 'MATCH(p:P)-[:R]->(l:L)<-[:R]-(q:Q) RETURN p,q,l', statistics())
        self.assertEqual(result['rows'], 2000)

    def anchored_statistics(self, query, rows=5):
        from myscripts.index_stage_statistics import stage_boundaries, stage_profile
        boundary, = stage_boundaries(query)
        stats = statistics().for_query('request')
        stats.selection_statistics['dataset_fingerprint'] = 'test-snapshot'
        profile = stage_profile(boundary, rows=rows, ndv={key: rows for key in boundary['keys']},
                                dataset_fingerprint='test-snapshot', query_id='request',
                                parameters=stats.parameter_values)
        stats.selection_statistics['query_stage_cardinalities'] = {'request': [profile]}
        return stats

    def test_distinct_anchor_does_not_cross_parameter_or_dataset_scope(self):
        query = 'MATCH(p:P) WHERE p.name=$name WITH DISTINCT p MATCH(q:Q) RETURN p,q'
        tree = node('DISTINCT', 1, node('SCAN_NODE_TABLE', 1, expression='p._ID'), expression='p')
        for change in ('parameter', 'dataset'):
            stats = self.anchored_statistics(query)
            if change == 'parameter': stats.parameter_values = {'name': 'common'}
            else: stats.selection_statistics['dataset_fingerprint'] = 'new-snapshot'
            result = estimate_plan(plan(tree), query, stats)
            self.assertEqual(result['rows'], 1)
            self.assertIn('stage_statistics:stage_identity_mismatch', result['unknown_statistics'])

    def test_aggregate_anchor_uses_group_expressions_before_top_k(self):
        query = ('MATCH(p:P) WITH p.name AS name,count(*) AS n '
                 'ORDER BY n DESC LIMIT 1 MATCH(q:Q) RETURN name,n,q')
        grouped = node('AGGREGATE', 2, node('SCAN_NODE_TABLE', 10, expression='p._ID'),
                       expression='Group By [p.name, ], Aggregate [n, ]')
        top = node('ORDER_BY', 1, grouped, expression='n SKIP 0 LIMIT 1')
        result = estimate_plan(plan(top), query, self.anchored_statistics(query, rows=5))
        self.assertEqual(result['rows'], 1)
        correction = next(x for x in result['cardinality_corrections'] if x['operator'] == 'AGGREGATE')
        self.assertEqual(correction['estimated_rows'], 5)
        self.assertIn('observed_equivalent_aggregate_boundary', correction['reason'])

    def test_distinct_anchor_replaces_independence_prior(self):
        query = 'MATCH(p:P) WITH DISTINCT p MATCH(q:Q) RETURN p,q'
        tree = node('DISTINCT', 1, node('SCAN_NODE_TABLE', 1, expression='p._ID'), expression='p')
        result = estimate_plan(plan(tree), query, self.anchored_statistics(query))
        self.assertEqual(result['rows'], 5)
        self.assertGreaterEqual(result['work'], 10)
        self.assertIn('observed_equivalent_distinct_boundary', result['cardinality_corrections'][-1]['reason'])

    def test_query_anchor_never_applies_to_unscoped_source(self):
        query = 'MATCH(p:P) WITH DISTINCT p MATCH(q:Q) RETURN p,q'
        stats = self.anchored_statistics(query)
        stats.query_id = None
        tree = node('DISTINCT', 1, node('SCAN_NODE_TABLE', 1, expression='p._ID'), expression='p')
        self.assertEqual(estimate_plan(plan(tree), query, stats)['rows'], 1)

    def test_same_alias_different_projection_does_not_match_anchor(self):
        original = 'MATCH(p:P) WITH DISTINCT p.id AS x MATCH(q:Q) RETURN x,q'
        rewrite = 'MATCH(p:P) WITH DISTINCT p.name AS x MATCH(q:Q) RETURN x,q'
        tree = node('DISTINCT', 1, node('SCAN_NODE_TABLE', 1, expression='p._ID'), expression='x')
        result = estimate_plan(plan(tree), rewrite, self.anchored_statistics(original))
        self.assertEqual(result['rows'], 1)

    def test_repeated_logical_distinct_boundary_is_ambiguous(self):
        query = 'MATCH(p:P) WITH DISTINCT p MATCH(q:Q) RETURN p,q'
        tree = node('DISTINCT', 1, node('DISTINCT', 1,
                    node('SCAN_NODE_TABLE', 1, expression='p._ID'), expression='p'), expression='p')
        self.assertEqual(estimate_plan(plan(tree), query, self.anchored_statistics(query))['rows'], 1)

    def test_typed_destination_excludes_unrelated_relation_partitions(self):
        tree=node('EXTEND',1010,node('SCAN_NODE_TABLE',5,expression='l._ID'),
                  expression='l<-rR_P_L,R_Q_L,-p Cardinality: 1010')
        result=estimate_plan(plan(tree),'MATCH(l:L)<-[:R]-(p:P) RETURN p',statistics())
        self.assertEqual(result['rows'],10)
        self.assertFalse(result['unknown_statistics'])

    def test_mixed_boolean_join_keeps_id_selectivity(self):
        left=node('SCAN_NODE_TABLE',10,expression='p._ID')
        right=node('SCAN_NODE_TABLE',10,expression='p._ID')
        tree=node('HASH_JOIN',10**12,left,right,
            expression='Join Type: LEFT, Join Conditions: p._ID=p._ID,EQUALS(p.name,$name)=True')
        result=estimate_plan(plan(tree),'MATCH(p:P) RETURN p',statistics())
        self.assertEqual(result['rows'],10)
        self.assertLess(result['work'],100)

    def test_parameter_skew_changes_rows_but_not_scan_work(self):
        tree=node('FILTER',2,node('SCAN_NODE_TABLE',10,expression='p._ID'),expression='EQUALS(p.name,$name)')
        stats=statistics().for_query('request')
        rare=estimate_plan(plan(tree),'MATCH(p:P) WHERE p.name=$name RETURN p',stats)
        stats.parameter_values={'name':'common'}
        common=estimate_plan(plan(tree),'MATCH(p:P) WHERE p.name=$name RETURN p',stats)
        self.assertEqual((rare['rows'],common['rows']),(1,9))
        self.assertEqual((rare['work'],common['work']),(20,20))

    def test_pushed_vertex_predicate_matches_separate_filter(self):
        scan = node('SCAN_NODE_TABLE', 10, expression='p._ID')
        pushed = node('GET_V', 10, scan,
                      expression='GET_V(EQUALS(p.name,$name)) Cardinality: 10')
        separate = node('FILTER', 10, scan, expression='EQUALS(p.name,$name)')
        stats = statistics().for_query('request')
        query = 'MATCH(p:P) WHERE p.name=$name RETURN p'
        rare = estimate_plan(plan(pushed), query, stats)
        self.assertEqual(rare['rows'], estimate_plan(plan(separate), query, stats)['rows'])
        self.assertEqual(rare['rows'], 1)
        # Scanning, fetching, and evaluating the predicate each visit all ten
        # inputs even when only one vertex survives.
        self.assertEqual(rare['work'], 31)
        stats.parameter_values = {'name': 'common'}
        common = estimate_plan(plan(pushed), query, stats)
        self.assertEqual((common['rows'], common['work']), (9, 39))

    def test_vertex_predicates_keep_nested_casts_and_interval_correlation(self):
        scan = node('SCAN_NODE_TABLE', 100, expression='q._ID')
        tree = node('GET_V', 100, scan, expression=
                    'GET_V(AND(GREATER_THAN(q.x,CAST($low,INT64)),'
                    'LESS_THAN(q.x,CAST($high,INT64)))) Cardinality: 100')
        result = estimate_plan(plan(tree), 'MATCH(q:Q) RETURN q',
                               statistics().for_query('request'))
        self.assertEqual(result['rows'], 10)

    def test_vertex_predicate_does_not_filter_same_range_twice(self):
        scan = node('SCAN_NODE_TABLE', 100, expression='q._ID')
        fetched = node('GET_V', 100, scan, expression=
                       'GET_V(LESS_THAN(q.x,$high)) Cardinality: 100')
        tree = node('FILTER', 100, fetched, expression='LESS_THAN(q.x,$high)')
        result = estimate_plan(plan(tree), 'MATCH(q:Q) RETURN q',
                               statistics().for_query('request'))
        self.assertEqual(result['rows'], 20)

    def test_unfiltered_vertex_fetch_preserves_input_rows(self):
        tree = node('GET_V', 1000, node('SCAN_NODE_TABLE', 100, expression='q._ID'),
                    expression='GET_V() Cardinality: 1000')
        result = estimate_plan(plan(tree), 'MATCH(q:Q) RETURN q', statistics())
        self.assertEqual((result['rows'], result['work']), (100, 300))

    def test_node_id_scan_is_correlated_only_when_its_binding_exists(self):
        tree=node('HASH_JOIN',1000,node('SCAN_NODE_TABLE',10,expression='p._ID'),
            node('SCAN_NODE_TABLE',100,expression='q._ID NodeIDScan'),
            expression='Join Type: INNER, Join Conditions: True=True')
        self.assertEqual(estimate_plan(plan(tree),'MATCH(p:P),(q:Q) RETURN p,q',statistics())['rows'],1000)

    def test_independent_join_branch_keeps_full_cross_product_work(self):
        left = node('FILTER', 1, node('SCAN_NODE_TABLE', 10, expression='p._ID'),
                    expression='EQUALS(p.name,$name)')
        right = node('CROSS_PRODUCT', 1000,
                     node('SCAN_NODE_TABLE', 10, expression='p._ID NodeIDScan'),
                     node('SCAN_NODE_TABLE', 100, expression='q._ID NodeIDScan'))
        tree = node('HASH_JOIN', 100, left, right,
                    expression='Join Type: INNER, Join Conditions: _4_p=_4_p')
        result = estimate_plan(plan(tree), 'MATCH(p:P),(q:Q) RETURN p,q',
                               statistics().for_query('request'))
        self.assertEqual(result['rows'], 100)
        self.assertGreaterEqual(result['work'], 1000)

    def test_two_bounds_use_interval_intersection(self):
        tree=node('FILTER',25,node('FILTER',50,node('SCAN_NODE_TABLE',100,expression='q._ID'),
            expression='GREATER_THAN(q.x,$low)'),expression='LESS_THAN(q.x,$high)')
        result=estimate_plan(plan(tree),'MATCH(q:Q) WHERE q.x>$low AND q.x<$high RETURN q',statistics().for_query('request'))
        self.assertEqual(result['rows'],10)

    def test_aggregate_alias_does_not_multiply_group_cardinality(self):
        first=node('AGGREGATE',1000,node('SCAN_NODE_TABLE',1000,expression='p._ID'),
                   expression='Group By [p, ], Aggregate [countA, ]')
        second=node('AGGREGATE',10**12,first,expression='Group By [p.id, score, ], Aggregate [countB, ]')
        query='MATCH(p:P) WITH p,count(*) AS countA WITH p,countA*100 AS score RETURN p.id,score,count(*) AS countB'
        self.assertEqual(estimate_plan(plan(second),query,statistics())['rows'],10)

    def test_opaque_scalar_group_is_not_assumed_unique(self):
        tree=node('AGGREGATE',100,node('SCAN_NODE_TABLE',100),expression='Group By [unprofiled, ], Aggregate [countA, ]')
        self.assertEqual(estimate_plan(plan(tree),'RETURN unprofiled,count(*) AS countA',statistics())['rows'],100)

    def test_parameter_alias_does_not_split_aggregate_groups(self):
        first=node('AGGREGATE',1000,node('SCAN_NODE_TABLE',1000,expression='p._ID'),
                   expression='Group By [p, start, ], Aggregate [countA, ]')
        second=node('AGGREGATE',10**12,first,expression='Group By [p, countA, ], Aggregate [countB, ]')
        query='MATCH(p:P) WITH p,$low AS start WITH p,start,count(*) AS countA RETURN p,countA,count(*) AS countB'
        result=estimate_plan(plan(second),query,statistics().for_query('request'))
        self.assertEqual(result['rows'],10)

    def test_recursive_work_counts_intermediate_vertices(self):
        stats=statistics();stats.edges={('NEXT','P','Q'):10}
        query='MATCH(p:P)-[:NEXT*0..]->(q:Q) RETURN q'
        tree=node('RECURSIVE_EXTEND',1,node('SCAN_NODE_TABLE',10,expression='p._ID'),expression='rel=, bound=p, nbr=q')
        result=estimate_plan(plan(tree),query,stats)
        self.assertEqual(result['rows'],10)
        self.assertGreater(result['work'],30)
        self.assertFalse(result['unknown_statistics'])

    def test_native_capacity_and_bidirectional_adjacency_are_charged(self):
        stats=statistics();stats.vertices['P']=10295
        plain=storage_bytes('vertex',[['P']],[{'type':'INT64'}],1,stats)
        present=storage_bytes('vertex',[['P']],[{'type':'INT64'}],1,stats,presence=True)
        self.assertEqual(plain['estimated_bytes'],110592)
        self.assertGreater(present['estimated_bytes'],plain['estimated_bytes'])
        derived=storage_bytes('derived_edge',[['P'],['L']],[],100,stats)
        self.assertGreater(derived['components'][0]['adjacency_bytes'],2*100*8)

    def test_anonymous_endpoints_retain_their_typed_domain(self):
        stats=statistics()
        first=node('EXTEND',1010,node('SCAN_NODE_TABLE',5,expression='l._ID'),
                   expression='l<-rR_P_L,R_Q_L,- Cardinality: 1010')
        # The unbound endpoint may be P or Q. The following expansion must
        # retain that anonymous domain rather than propagate raw row inflation.
        second=node('EXTEND',10**12,first,expression='-R_P_L,R_Q_L,->x Cardinality: 1000000000000')
        result=estimate_plan(plan(second),'MATCH(l:L)<-[:R]-()-[:R]->(x:L) RETURN x',stats)
        self.assertLess(result['rows'],10000)
        self.assertFalse(result['unknown_statistics'])

    def test_shortest_paths_are_not_exponentially_many_walks(self):
        stats=statistics();stats.edges={('NEXT','P','P'):20}
        tree=node('RECURSIVE_EXTEND',10**16,node('SCAN_NODE_TABLE',10,expression='p._ID'),
                  expression='rel=path, bound=p, nbr=q')
        query='MATCH(p:P)-[path:NEXT* WSHORTEST(weight)]-(q:P) RETURN p,q'
        result=estimate_plan(plan(tree),query,stats)
        self.assertTrue(result['weighted_shortest_proxy'])
        self.assertEqual(result['rows'],100)
        self.assertEqual(result['work'],10+10*(10+2*20)*4)
        self.assertFalse(result['unknown_statistics'])

    def test_internal_empty_edge_hint_cannot_bypass_transactional_capacity(self):
        stats=statistics()
        stats.vertices.update(P=10000,L=20000)
        growing=storage_bytes('derived_edge',[['P'],['L']],[],100000,stats)
        packed=storage_bytes('derived_edge',[['P'],['L']],[],100000,stats,exact_empty_batch=True)
        self.assertEqual(packed['estimated_bytes'],growing['estimated_bytes'])
        self.assertEqual(packed['components'][0]['outgoing_slots'],215000)
        self.assertEqual(packed['components'][0]['incoming_slots'],280000)
        payload=storage_bytes('derived_edge',[['P'],['L']],[{'type':'INT64'}],100000,stats,exact_empty_batch=True)
        self.assertFalse(payload['components'][0]['exact_empty_batch'])


if __name__=='__main__':unittest.main()
