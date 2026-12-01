"""Budget rows and CSR padding are bounded without materializing a candidate."""
import copy
import itertools
import math
import struct
import unittest

from myscripts.estimate_bi_index_costs import Statistics
from myscripts.index_native_storage_model import (
    adjacency_capacity_bound, allocated, materialized_row_bound,
    key_pair_domain_bound, source_binding_bound, storage_bytes, uniform_adjacency_capacity, vertex_capacity,
)
from selection.budget import price_candidate_storage, reprice_candidates
from selection.select import digest


def statistics(vertices, edges):
    """Exact base moments from a small multigraph, independent of the model."""
    tables = {}
    for relation, source, target, left, right in edges:
        tables.setdefault((relation, source, target), []).append((left, right))
    degrees, endpoints = {}, []
    types = {}
    for (relation, source, target), records in tables.items():
        types.setdefault(relation, []).append(dict(source_vertex=source, destination_vertex=target,
                                                 count=len(records)))
        for direction, label, column in [('OUT', source, 0), ('IN', target, 1)]:
            counts = [sum(record[column] == i for record in records) for i in range(vertices[label])]
            key = (relation, source, target, direction)
            degrees[key] = (label, counts)
            endpoints.append(dict(relationship=relation, source_vertex=source,
                destination_vertex=target, direction=direction, edge_count=len(records),
                vertex_count=vertices[label], nonzero_vertex_count=sum(v != 0 for v in counts),
                max_degree=max(counts, default=0),
                distinct_endpoint_pair_count=len(set(records))))
    def endpoint(key):
        return dict(zip(('relationship', 'source_vertex', 'destination_vertex', 'direction'), key))
    pairs = [dict(first=endpoint(a), second=endpoint(b),
                  degree_product_sum=sum(x*y for x, y in zip(da, db)))
             for a, (la, da) in degrees.items() for b, (lb, db) in degrees.items() if la == lb]
    return dict(vertex_type_statistics=[dict(type_name=k, count=v) for k, v in vertices.items()],
        edge_type_statistics=[dict(type_name=k, vertex_type_pair_statistics=v) for k, v in types.items()],
        degree_statistics=dict(version=1, complete=True, distinct_pair_count_complete=True,
            scope='visible_typed_directed_endpoint_degrees', endpoints=endpoints, pairs=pairs))


def candidate(source='MATCH (a:A)-[:R]->(g:G)<-[:S]-(b:B) RETURN a,b,COUNT(*)', *, bag=False):
    return dict(id='I-test', definition_key='definition', kind=0 if bag else 1,
                source_query=source, keys=['a', 'b'],
                nodes=[dict(binding=n, labels=[label]) for n, label in [('a','A'),('b','B'),('g','G')]],
                columns=[] if bag else [dict(kind=1, type='INT64', distinct=False)],
                storage=dict(kind='derived_edge', unique_key=not bag, relationship_type='SUMMARY'))


class StorageRowBounds(unittest.TestCase):
    def setUp(self):
        self.data = statistics({'A': 10, 'B': 10, 'G': 3}, [
            ('R','A','G',0,0), ('R','A','G',1,0), ('R','A','G',2,0), ('R','A','G',3,2),
            ('S','B','G',0,0), ('S','B','G',1,0), ('S','B','G',2,2)])

    def test_shared_vertex_moment_replaces_independence_for_budget_only(self):
        result = price_candidate_storage(candidate(), {'rows': 1}, self.data)
        self.assertEqual(result['estimated_source_rows'], 1)
        self.assertEqual(result['estimated_materialized_rows'], 1)
        self.assertEqual(result['storage_budget_rows'], 7)
        self.assertEqual(result['storage_row_bound']['evidence'][-1]['method'], 'shared_vertex_degree_product')
        self.assertFalse(result['storage_row_bound']['changes_query_cost_cardinality'])
        self.assertFalse(result['storage_row_bound']['uses_measured_candidate_rows'])

    def test_orientations_and_filters_preserve_the_same_safe_moment(self):
        for source in (
            'MATCH (g:G)<-[:R]-(a:A) MATCH (g)<-[:S]-(b:B) RETURN a,b,COUNT(*)',
            'MATCH (g:G)-[:R]-(a:A) MATCH (g)-[:S]-(b:B) WHERE a.x=2 RETURN a,b,COUNT(*)',
            'MATCH (a:A {x:2})-[:R {score:1}]->(g:G)<-[:S]-(b:B) RETURN a,b,COUNT(*)',
            'MATCH (a:A)-[:R]->(g:G)<-[:S]-(b:B) WHERE NOT EXISTS { MATCH (a)-[:T]->(b) } RETURN a,b,COUNT(*)'):
            with self.subTest(source=source):
                self.assertEqual(materialized_row_bound(candidate(source), self.data)['rows'], 7)

    def test_bag_keeps_parallel_bindings_above_endpoint_domain(self):
        data = statistics({'A':1,'B':1}, [('R','A','B',0,0)]*12)
        c = candidate('MATCH (a:A)-[:R]->(b:B) RETURN a,b', bag=True)
        self.assertEqual(materialized_row_bound(c, data)['rows'], 12)
        c.update(kind=1, columns=[dict(kind=1, type='INT64')])
        c['storage']['unique_key'] = True
        self.assertEqual(materialized_row_bound(c, data)['rows'], 1)

    def test_same_label_undirected_keeps_both_ordered_orientations(self):
        data = statistics({'P':2}, [('R','P','P',0,1), ('R','P','P',1,1)])
        c = candidate('MATCH (a:P)-[:R]-(b:P) RETURN a,b', bag=True)
        c['nodes'] = [dict(binding=n, labels=['P']) for n in ('a','b')]
        self.assertEqual(source_binding_bound(c, data)['rows'], 4)
        c['source_query'] = 'MATCH (a:P)-[:R]-(g:P)-[:R]-(b:P) RETURN a,b'
        c['nodes'].append(dict(binding='g', labels=['P']))
        result = source_binding_bound(c, data)
        # Incidence degrees are [1,3], including the loop in both directions.
        self.assertEqual(result['rows'], 1*1+3*3)
        self.assertEqual(len(result['evidence'][-1]['moments']), 4)

    def test_missing_or_stale_moments_never_make_a_partial_sum_bound(self):
        for change in ('incomplete', 'missing', 'stale'):
            data = copy.deepcopy(self.data)
            if change == 'incomplete': data['degree_statistics']['complete'] = False
            if change == 'missing': data['degree_statistics']['pairs'] = []
            if change == 'stale':
                for endpoint in data['degree_statistics']['endpoints']:
                    endpoint['edge_count'] += 1
            with self.subTest(change=change):
                result = source_binding_bound(candidate(), data)
                # Complete maxima independently prove 4 * max_degree(S)=8
                # when only the pair moments are missing. Incomplete/stale
                # endpoint evidence still falls back to the edge product.
                self.assertEqual(result['rows'], 8 if change == 'missing' else 4*3)
                self.assertNotIn('shared_vertex_degree_product',
                                 [item['method'] for item in result['evidence']])

    def creator_reply_tree(self, *, bag=False):
        c = candidate('MATCH (m:C:T)-[:CREATOR_C_P|CREATOR_T_P]->(b:P), '
            '(c:C)-[:CREATOR_C_P]->(a:P), (c:C)-[:REPLY_C_C|REPLY_C_T]->(m:C:T) '
            'RETURN a,b' + ('' if bag else ',COUNT(*)'), bag=bag)
        c['nodes'] = [dict(binding=n, labels=labels) for n, labels in
                      [('a',['P']), ('b',['P']), ('c',['C']), ('m',['C','T'])]]
        data = statistics({'P':10, 'C':3, 'T':2}, [
            ('CREATOR','C','P',0,0), ('CREATOR','C','P',1,1), ('CREATOR','C','P',2,2),
            ('CREATOR','T','P',0,3), ('CREATOR','T','P',1,4),
            ('REPLY','C','C',0,1), ('REPLY','C','C',0,1),
            ('REPLY','C','T',1,0), ('REPLY','C','T',2,1)])
        return c, data

    def test_tree_bound_anchors_parallel_typed_edges_before_functional_extensions(self):
        c, data = self.creator_reply_tree(bag=True)
        # The source produces (0,1) twice, (1,3), and (2,4). The four physical
        # reply edges remain four bindings despite three distinct key pairs.
        result = materialized_row_bound(c, data)
        self.assertEqual(result['rows'], 4)
        proof = result['evidence'][-1]
        self.assertEqual(proof['method'], 'edge_seeded_tree_degree_bound')
        self.assertEqual(proof['seed_edge_occurrence'], 2)
        self.assertEqual(proof['seed_binding_rows'], 4)
        self.assertEqual([e['maximum_extensions'] for e in proof['tree_extensions']], [1, 1])
        # Grouping may reduce four source rows to three groups, but neither
        # the price nor its bound substitutes a measured group count.
        c, _ = self.creator_reply_tree()
        priced = price_candidate_storage(c, {'rows': 1}, data)
        self.assertEqual(priced['storage_budget_rows'], 4)
        self.assertEqual(priced['estimated_source_rows'], 1)
        self.assertFalse(priced['storage_row_bound']['changes_query_cost_cardinality'])

    def test_tree_bound_preserves_nonfunctional_creator_multiplicity_in_bags(self):
        data = statistics({'P':2, 'C':1, 'T':1},
            [('CREATOR','C','P',0,0)]*2 + [('CREATOR','T','P',0,1)]*3 +
            [('REPLY','C','T',0,0)]*4)
        for source in (
            'MATCH (c:C)-[:CREATOR]->(a:P), (c:C)-[:REPLY]->(t:T), '
            '(t:T)-[:CREATOR]->(b:P) RETURN a,b',
            'MATCH (a:P)<-[:CREATOR]-(c:C)-[:REPLY]->(t:T)-[:CREATOR]->(b:P) RETURN a,b',
            'MATCH (a:P)-[:CREATOR]-(c:C)-[:REPLY]-(t:T)-[:CREATOR]-(b:P) RETURN a,b'):
            c = candidate(source, bag=True)
            c['nodes'] = [dict(binding=n, labels=[label]) for n, label in
                          [('a','P'), ('b','P'), ('c','C'), ('t','T')]]
            with self.subTest(source=source):
                # 2 creator choices * 4 reply choices * 3 creator choices;
                # one ordered endpoint pair does not turn this bag into one row.
                self.assertEqual(materialized_row_bound(c, data)['rows'], 24)
                grouped = copy.deepcopy(c)
                grouped.update(kind=1, columns=[dict(kind=1, type='INT64')])
                grouped['storage']['unique_key'] = True
                self.assertEqual(materialized_row_bound(grouped, data)['rows'], 4)

    def test_tree_bound_missing_incomplete_or_stale_maxima_uses_global_counts(self):
        for mode in ('missing', 'incomplete', 'stale', 'fractional', 'boolean'):
            c, data = self.creator_reply_tree(bag=True)
            data['degree_statistics']['pairs'] = []
            if mode == 'incomplete':
                data['degree_statistics']['complete'] = False
            for endpoint in data['degree_statistics']['endpoints']:
                if mode == 'missing':
                    endpoint.pop('max_degree')
                elif mode == 'stale':
                    endpoint['edge_count'] += 1
                elif mode == 'fractional':
                    endpoint['max_degree'] = 0.5
                elif mode == 'boolean':
                    endpoint['max_degree'] = True
            with self.subTest(mode=mode):
                result = source_binding_bound(c, data)
                # An owner is either C or T, so even whole-table counts allow
                # 5 seed creators * max(2 incoming C, 2 incoming T) * 3 creators.
                self.assertEqual(result['rows'], 5*2*3)
                for proof in result['evidence']:
                    for extension in proof.get('tree_extensions', []):
                        self.assertTrue(all(branch['statistic'] == 'filtered_atom_count'
                                            for branch in extension['branches']))

    def test_tree_bound_does_not_drop_cycle_or_disconnected_atom_multiplicity(self):
        c = candidate('MATCH (a:A)-[:R]->(g:G)<-[:S]-(b:B), '
                      '(a:A)-[:T]->(b:B) RETURN a,b', bag=True)
        data = statistics({'A':1, 'B':1, 'G':1},
            [('R','A','G',0,0)]*2 + [('S','B','G',0,0)]*3 + [('T','A','B',0,0)]*4)
        result = materialized_row_bound(c, data)
        self.assertEqual(result['rows'], 24)
        self.assertNotIn('edge_seeded_tree_degree_bound', [e['method'] for e in result['evidence']])

    def test_additional_edges_and_isolated_nodes_multiply_the_safe_bound(self):
        data = copy.deepcopy(self.data)
        data['vertex_type_statistics'].append(dict(type_name='X', count=5))
        c = candidate('MATCH (a:A)-[:R]->(g:G)<-[:S]-(b:B) MATCH (x:X),(y:A)-[:R]->(z:G) RETURN a,b,COUNT(*)')
        self.assertEqual(source_binding_bound(c, data)['rows'], 7*4*5)

    def test_self_loop_binding_uses_edge_product_without_arbitrary_incidence(self):
        data = statistics({'P':2}, [('R','P','P',0,1), ('R','P','P',1,1)])
        c = candidate('MATCH (a:P)-[:R]-(a) MATCH (a)-[:R]-(b:P) RETURN a,b', bag=True)
        c['nodes'] = [dict(binding=n, labels=['P']) for n in ('a','b')]
        result = source_binding_bound(c, data)
        self.assertEqual(result['rows'], 16)
        self.assertEqual(len(result['evidence']), 1)

    def test_unsupported_reading_scopes_use_unique_domain_or_explicitly_defer_bag(self):
        for source in (
            'OPTIONAL MATCH (a:A)-[:R]->(b:B) RETURN a,b,COUNT(*)',
            'MATCH (a:A) UNWIND [1,2] AS x MATCH (b:B) RETURN a,b,COUNT(*)',
            'MATCH (a:A)-[:R*1..3]-(b:B) RETURN a,b,COUNT(*)'):
            with self.subTest(source=source):
                self.assertEqual(materialized_row_bound(candidate(source), self.data)['rows'], 100)
                with self.assertRaisesRegex(ValueError, 'No metadata row bound'):
                    materialized_row_bound(candidate(source, bag=True), self.data)

    def test_unknown_relation_statistics_do_not_mean_empty_source(self):
        c = candidate('MATCH (a:A)-[:NEW_TABLE]->(b:B) RETURN a,b', bag=True)
        with self.assertRaisesRegex(ValueError, 'absent from base statistics'):
            source_binding_bound(c, self.data)
        with self.assertRaisesRegex(ValueError, 'No metadata row bound'):
            materialized_row_bound(c, self.data)

    def test_typed_child_relationship_alias_keeps_physical_pair_identity(self):
        data = statistics({'A':2,'B':2,'G':1}, [
            ('R','A','G',0,0),('R','B','G',0,0),('R','B','G',1,0)])
        c = candidate('MATCH (a:A:B)-[:R_A_G]->(g:G) RETURN a,g', bag=True)
        c['nodes'] = [dict(binding='a',labels=['A','B']),dict(binding='g',labels=['G'])]
        c['keys'] = ['a','g']
        self.assertEqual(source_binding_bound(c, data)['rows'], 1)
        c['source_query'] = 'MATCH (g:G)<-[:R_A_G]-(a:A:B) RETURN a,g'
        self.assertEqual(source_binding_bound(c, data)['rows'], 1)
        c['source_query'] = 'MATCH (a:A:B)-[:R|R_A_G]->(g:G) RETURN a,g'
        self.assertEqual(source_binding_bound(c, data)['rows'], 3)
        c.update(kind=1, columns=[dict(kind=1, type='INT64')])
        c['storage']['unique_key'] = True
        c['source_query'] = 'MATCH (a:A:B)-[:R_A_G]->(g:G) WITH a,g RETURN a,g'
        self.assertEqual(key_pair_domain_bound(c, data)['rows'], 1)

    def test_child_alias_collision_or_absent_table_does_not_mean_empty_source(self):
        data = statistics({'A':2,'B':2,'G':1}, [
            ('R','A','G',0,0),('R_A_G','B','G',0,0)])
        c = candidate('MATCH (a:A)-[:R_A_G]->(g:G) RETURN a,g', bag=True)
        c['nodes'] = [dict(binding='a',labels=['A']),dict(binding='g',labels=['G'])]
        c['keys'] = ['a','g']
        with self.assertRaisesRegex(ValueError, 'ambiguous typed statistics'):
            source_binding_bound(c, data)
        c['source_query'] = c['source_query'].replace('R_A_G', 'R_G_A')
        with self.assertRaisesRegex(ValueError, 'absent from base statistics'):
            source_binding_bound(c, data)
        # A canonical spelling can also collide when labels contain '_'.
        data = statistics({'A_B':1,'C':1,'A':1,'B_C':1}, [
            ('R','A_B','C',0,0),('R','A','B_C',0,0)])
        c['source_query'] = 'MATCH (a:A_B)-[:R_A_B_C]->(g:C) RETURN a,g'
        c['nodes'] = [dict(binding='a',labels=['A_B']),dict(binding='g',labels=['C'])]
        with self.assertRaisesRegex(ValueError, 'ambiguous typed statistics'):
            source_binding_bound(c, data)

    def test_fractional_boolean_or_negative_base_counts_cannot_prove_a_bound(self):
        for value in (True, 1.5, '3', -1):
            for where in ('node', 'edge'):
                data = copy.deepcopy(self.data)
                row = (data['vertex_type_statistics'][0] if where == 'node' else
                       data['edge_type_statistics'][0]['vertex_type_pair_statistics'][0])
                row['count'] = value
                with self.subTest(value=value, where=where):
                    with self.assertRaisesRegex(ValueError, 'nonnegative integers'):
                        materialized_row_bound(candidate(), data)

    def test_dense_carriers_validate_counts_before_declaring_slot_bound(self):
        c = candidate('MATCH (a:A)-[:R]->(b:B) RETURN a,COUNT(*)')
        c['keys'] = ['a']; c['storage']['kind'] = 'vertex'
        data = copy.deepcopy(self.data)
        data['vertex_type_statistics'][0]['count'] = 3.5
        with self.assertRaisesRegex(ValueError, 'nonnegative integers'):
            price_candidate_storage(c, {'rows': 1}, data)

    def pipeline(self):
        c = candidate('MATCH (b:B)-[:S]->(g:G) WITH g,COUNT(*) AS n '
            'MATCH (g)<-[:R]-(a:A) WITH a AS aa,g AS gg,SUM(n) AS value '
            'RETURN aa AS key_0,gg AS key_1,value')
        c.update(kind=5, keys=['key_0','key_1'],
                 nodes=[dict(binding='key_0',labels=['A']),dict(binding='key_1',labels=['G'])])
        return c

    def test_unique_alias_pipeline_uses_base_pair_domain_independently_of_count_multiplicity(self):
        result = materialized_row_bound(self.pipeline(), self.data)
        self.assertEqual(result['rows'], 4)
        proof = result['evidence'][-1]
        self.assertEqual(proof['method'], 'mandatory_base_edge_unique_key_pair_domain')
        self.assertEqual(proof['key_bindings'], ['a','g'])
        self.assertEqual(proof['stage'], 1)
        self.assertEqual(proof['branches'][0]['statistic'], 'distinct_endpoint_pair_count')
        self.assertIsNotNone(result['unsupported_source_bound'])  # No flat full-source proof was invented.

    def test_pair_domain_can_deduplicate_parallel_edges_only_for_unique_carrier(self):
        data = statistics({'A':10,'G':3,'B':10}, [('R','A','G',0,0)]*5+[('S','B','G',0,0)])
        c = self.pipeline()
        self.assertEqual(materialized_row_bound(c, data)['rows'], 1)
        data['degree_statistics']['distinct_pair_count_complete'] = False
        self.assertEqual(materialized_row_bound(c, data)['rows'], 5)
        c['storage']['unique_key'] = False
        self.assertIsNone(key_pair_domain_bound(c, data))
        with self.assertRaisesRegex(ValueError, 'No metadata row bound'):
            materialized_row_bound(c, data)

    def test_pair_alias_proof_stops_at_expanding_optional_recursive_and_computed_keys(self):
        original = self.pipeline()
        for before, after in (
            ('MATCH (g)<-[:R]-(a:A)', 'OPTIONAL MATCH (g)<-[:R]-(a:A)'),
            ('MATCH (g)<-[:R]-(a:A)', 'UNWIND [1,2] AS x MATCH (g)<-[:R]-(a:A)'),
            ('MATCH (g)<-[:R]-(a:A)', 'MATCH (g)<-[:R*1..3]-(a:A)'),
            ('a AS aa', 'CASE WHEN TRUE THEN a ELSE a END AS aa')):
            c = copy.deepcopy(original)
            c['source_query'] = c['source_query'].replace(before, after)
            with self.subTest(after=after):
                self.assertIsNone(key_pair_domain_bound(c, self.data))
                self.assertEqual(materialized_row_bound(c, self.data)['rows'], 30)

    def test_pair_alias_proof_does_not_cross_dropped_and_rebound_names(self):
        c = self.pipeline()
        c['source_query'] = ('MATCH (a:A)-[:R]->(g:G) WITH a AS old_a,g AS old_g '
                            'MATCH (a:A),(g:G) RETURN a AS key_0,g AS key_1')
        self.assertIsNone(key_pair_domain_bound(c, self.data))
        self.assertEqual(materialized_row_bound(c, self.data)['rows'], 30)

    def test_pair_domain_same_label_undirected_accounts_for_both_key_orders(self):
        data = statistics({'P':3}, [('R','P','P',0,1)]*5+[('R','P','P',1,1)])
        c = candidate('MATCH (a:P)-[:R]-(b:P) WITH a,b,COUNT(*) AS n RETURN a,b,n')
        c['nodes'] = [dict(binding=n,labels=['P']) for n in ('a','b')]
        result = key_pair_domain_bound(c, data)
        self.assertEqual(result['rows'], 4)  # Safe sum; the self-loop overlaps the two orders.
        self.assertEqual(len(result['evidence'][0]['branches']), 2)

    def test_pair_alias_swap_keeps_ordered_key_types(self):
        c = self.pipeline()
        c['source_query'] = ('MATCH (a:A)-[:R]->(g:G) WITH g AS x,a AS y '
                             'RETURN x AS key_0,y AS key_1')
        c['nodes'] = [dict(binding='key_0',labels=['G']),dict(binding='key_1',labels=['A'])]
        result = key_pair_domain_bound(c, self.data)
        self.assertEqual(result['rows'], 4)
        self.assertEqual(result['evidence'][0]['key_bindings'], ['g','a'])
        self.assertEqual(result['evidence'][0]['branches'][0]['table'], ['R','A','G'])

    def test_typed_pair_domains_do_not_merge_equal_local_node_ids(self):
        data = statistics({'A':1,'B':1,'G':1}, [('R','A','G',0,0),('R','B','G',0,0)])
        c = candidate('MATCH (a:A:B)-[:R]->(g:G) WITH a,g,COUNT(*) AS n RETURN a,g,n')
        c['keys'] = ['a','g']
        c['nodes'] = [dict(binding='a',labels=['A','B']),dict(binding='g',labels=['G'])]
        result = key_pair_domain_bound(c, data)
        self.assertEqual(result['rows'], 2)
        self.assertEqual(len(result['evidence'][0]['branches']), 2)

    def test_union_and_ambiguous_projection_cannot_borrow_an_earlier_edge_domain(self):
        c = self.pipeline()
        c['source_query'] = ('MATCH (a:A)-[:R]->(g:G) RETURN a AS key_0,g AS key_1 '
                             'UNION MATCH (a:A),(g:G) RETURN a AS key_0,g AS key_1')
        self.assertEqual(materialized_row_bound(c, self.data)['rows'], 30)
        c['source_query'] = ('MATCH (a:A)-[:R]->(g:G) WITH a AS x,g AS x,g AS y '
                             'RETURN x AS key_0,y AS key_1')
        self.assertIsNone(key_pair_domain_bound(c, self.data))

    def test_repricing_reuses_point_evidence_and_rejects_changed_definition(self):
        c = candidate()
        old = {c['id']: dict(source_query_sha256=digest(c['source_query']),
            definition_key=c['definition_key'], estimated_source_rows=1)}
        enumeration = dict(input={'queries':[]}, candidates=[c])
        new = reprice_candidates(enumeration, old, self.data)
        self.assertEqual(new[c['id']]['estimated_source_rows'], 1)
        self.assertEqual(new[c['id']]['storage_budget_rows'], 7)
        self.assertEqual(set(old[c['id']]), {'source_query_sha256','definition_key','estimated_source_rows'})
        c['source_query'] += ' '
        with self.assertRaisesRegex(ValueError, 'differs from candidate'):
            reprice_candidates(enumeration, old, self.data)

    def filtered_data(self):
        edges = [('R','A','B',0,0)] * 5 + [('R','A','B',1,1)] * 2 + [('R','A','B',2,2)]
        data = statistics({'A':3, 'B':3}, edges)
        rows = []
        for name, count, nonzero, maximum, squares in [('rare',1,1,1,1), ('common',2,2,5,29)]:
            rows.append(dict(value=name, count=count, endpoint_degrees=[dict(
                relationship='R', source_vertex='A', destination_vertex='B', direction='IN',
                edge_count=1 if name == 'rare' else 7, nonzero_vertex_count=nonzero,
                max_degree=maximum, degree_square_sum=squares)]))
        data['property_statistics'] = dict(version=1, scope='visible_typed_vertex_properties',
            properties=[dict(vertex_type='B', property='name', type='STRING',
                             vertex_count=3, null_count=0, complete=True, values=rows)])
        c = candidate("MATCH (a:A)-[:R]->(b:B) WHERE ((b.name='rare')) RETURN a,b", bag=True)
        return data, c

    def test_complete_property_histogram_uses_source_conditional_degree_not_selectivity(self):
        data, c = self.filtered_data()
        self.assertEqual(source_binding_bound(c, data)['rows'], 1)
        # Source statistics do not require candidate materialization and never
        # replace the planner's independent point cardinality.
        priced = price_candidate_storage(c, {'rows': 900}, data)
        self.assertEqual(priced['estimated_source_rows'], 900)
        self.assertEqual(priced['storage_budget_rows'], 1)
        c['source_query'] = c['source_query'].replace("'rare'", "'absent'")
        self.assertEqual(source_binding_bound(c, data)['rows'], 0)

    def test_property_filter_is_typed_and_only_uses_implied_source_conjuncts(self):
        data, c = self.filtered_data()
        for predicate, expected in [("'rare'=b.name", 1),
                ("b.name='rare' AND a.unknown>9", 1),
                ("b.name='rare' OR a.unknown>9", 8),
                ("NOT(b.name='rare')", 8), ("b.name=1", 8),
                ("toString(b.name)='rare'", 8), ("b.name='r\\are'", 8)]:
            c['source_query'] = 'MATCH (a:A)-[:R]->(b:B) WHERE '+predicate+' RETURN a,b'
            with self.subTest(predicate=predicate):
                self.assertEqual(source_binding_bound(c, data)['rows'], expected)
        c['source_query'] = "MATCH (a:A)-[:R]->(b:B) RETURN a,b"
        c['predicates'] = [{'cypher': "b.name='rare'"}]
        self.assertEqual(source_binding_bound(c, data)['rows'], 8)

    def test_incomplete_or_inconsistent_property_metadata_cannot_prove_a_small_bound(self):
        data, c = self.filtered_data()
        for change in ('incomplete', 'population', 'missing_value', 'duplicate_value', 'boolean_count'):
            altered = copy.deepcopy(data)
            prop = altered['property_statistics']['properties'][0]
            if change == 'incomplete': prop['complete'] = False
            if change == 'population': prop['vertex_count'] = 4
            if change == 'missing_value': prop['values'].pop()
            if change == 'duplicate_value': prop['values'][1]['value'] = 'rare'
            if change == 'boolean_count': prop['values'][0]['count'] = True
            with self.subTest(change=change):
                self.assertEqual(source_binding_bound(c, altered)['rows'], 8)

    def test_missing_or_wrong_direction_conditional_degree_uses_safe_maximum(self):
        data, c = self.filtered_data()
        for row in data['property_statistics']['properties'][0]['values']:
            row['endpoint_degrees'][0]['direction'] = 'OUT'
        self.assertEqual(source_binding_bound(c, data)['rows'], 5)
        for endpoint in data['degree_statistics']['endpoints']:
            endpoint.pop('max_degree')
        self.assertEqual(source_binding_bound(c, data)['rows'], 8)

    def test_inconsistent_complete_conditional_totals_do_not_underestimate(self):
        data, c = self.filtered_data()
        # All vertices have a known value, so conditional edge populations
        # must sum to the eight base edges. A stale zero for the rare bucket
        # must not make the physical index appear empty.
        data['property_statistics']['properties'][0]['values'][0]['endpoint_degrees'][0]['edge_count'] = 0
        self.assertEqual(source_binding_bound(c, data)['rows'], 5)
        for endpoint in data['degree_statistics']['endpoints']:
            endpoint.pop('max_degree')
        self.assertEqual(source_binding_bound(c, data)['rows'], 8)

    def test_conditional_bound_preserves_parallel_edges_and_both_directions(self):
        data, c = self.filtered_data()
        c['source_query'] = "MATCH (a:A)-[:R]-(b:B) WHERE b.name='common' RETURN a,b"
        self.assertEqual(source_binding_bound(c, data)['rows'], 7)

    def recursive(self, edges):
        data = statistics({'C':4,'P':2}, edges)
        c = candidate('MATCH (c:C:P)-[:NEXT|ROOT*0..]->(p:P) RETURN c,p', bag=True)
        c['nodes'] = [dict(binding='c',labels=['C','P']),dict(binding='p',labels=['P'])]
        c['keys'] = ['c','p']
        return data, c

    def test_functional_recursive_paths_to_terminal_type_have_linear_storage_bound(self):
        # C0 -> C1 -> P0; C2 <-> C3 is a cycle with no escape to P. A
        # cycle does not create additional terminating paths in this graph.
        data, c = self.recursive([('NEXT','C','C',0,1),('NEXT','C','C',2,3),
                                 ('NEXT','C','C',3,2),('ROOT','C','P',1,0)])
        result = materialized_row_bound(c, data)
        self.assertEqual(result['rows'], 6)
        self.assertEqual(result['evidence'][-1]['method'], 'terminal_functional_recursive_source')
        c['source_query'] = 'MATCH (p:P)<-[:NEXT|ROOT*0..]-(c:C:P) RETURN c,p'
        self.assertEqual(materialized_row_bound(c, data)['rows'], 6)
        c['source_query'] = 'MATCH (c:C:P)-[:NEXT_C_C|ROOT_C_P*0..]->(p:P) RETURN c,p'
        self.assertEqual(materialized_row_bound(c, data)['rows'], 6)
        c['source_query'] = 'MATCH (c:C:P)-[:NEXT|NEXT_C_C|ROOT_C_P*0..]->(p:P) RETURN c,p'
        self.assertEqual(materialized_row_bound(c, data)['rows'], 6)

    def test_recursive_proof_rejects_multiple_parents_and_overlapping_relation_types(self):
        for edges in ([('NEXT','C','C',0,1),('ROOT','C','P',0,0)],
                      [('NEXT','C','C',0,1),('ROOT','C','P',1,0),('ROOT','C','P',1,1)],
                      [('NEXT','C','C',0,1),('ROOT','C','P',1,0),('ROOT','C','P',1,0)]):
            data, c = self.recursive(edges)
            with self.subTest(edges=edges), self.assertRaisesRegex(ValueError, 'No metadata row bound'):
                materialized_row_bound(c, data)

    def test_functional_recursive_tree_extension_uses_proved_reverse_maximum(self):
        data = statistics({'C':4,'P':2,'F':3}, [
            ('NEXT','C','C',0,1),('NEXT','C','C',2,3),
            ('NEXT','C','C',3,2),('ROOT','C','P',1,0),
            ('CONTAINS','F','P',0,0),('CONTAINS','F','P',1,1)])
        c = candidate('MATCH (f:F)-[:CONTAINS_F_P]->(p:P), '
                      '(c:C:P)-[:NEXT_C_C|ROOT_C_P*0..]->(p) RETURN c,f', bag=True)
        c['nodes'] = [dict(binding='c',labels=['C','P']),dict(binding='p',labels=['P']),
                      dict(binding='f',labels=['F'])]
        c['keys'] = ['c','f']
        result = materialized_row_bound(c, data)
        self.assertEqual(result['rows'], 6)
        proof = result['evidence'][-1]
        self.assertEqual(proof['method'], 'terminal_functional_recursive_tree_source')
        self.assertEqual(proof['tree_extensions'][-1]['branches'][0]['endpoint'],
                         ['CONTAINS','F','P','IN'])
        # Parallel container edges count as distinct source witnesses.
        data = statistics({'C':4,'P':2,'F':3}, [
            ('NEXT','C','C',0,1),('ROOT','C','P',1,0),
            ('CONTAINS','F','P',0,0),('CONTAINS','F','P',0,0)])
        self.assertEqual(materialized_row_bound(c, data)['rows'], 12)
        for endpoint in data['degree_statistics']['endpoints']:
            if endpoint['relationship'] == 'CONTAINS': endpoint.pop('max_degree')
        self.assertEqual(materialized_row_bound(c, data)['rows'], 12)

    def test_recursive_tree_does_not_ignore_extra_isolated_or_cyclic_atoms(self):
        data, c = self.recursive([('NEXT','C','C',0,1),('ROOT','C','P',1,0)])
        for suffix in (', (extra:P)', ', (c)-[:ROOT]->(p)',
                       ', (extra:P)-[:ROOT]->(p), (extra)-[:ROOT]->(c)'):
            changed = dict(c, source_query=c['source_query'].replace(' RETURN', suffix + ' RETURN'))
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, 'No metadata row bound'):
                materialized_row_bound(changed, data)

    def test_recursive_proof_requires_terminal_endpoints_and_complete_local_evidence(self):
        data, c = self.recursive([('NEXT','C','C',0,1),('ROOT','C','P',1,0)])
        for change in ('missing_maximum', 'missing_cross_moment', 'unknown_relation', 'nonterminal', 'undirected'):
            altered, changed = copy.deepcopy(data), copy.deepcopy(c)
            if change == 'missing_maximum':
                for endpoint in altered['degree_statistics']['endpoints']: endpoint.pop('max_degree')
            if change == 'missing_cross_moment': altered['degree_statistics']['pairs'] = []
            if change == 'unknown_relation': changed['source_query'] = changed['source_query'].replace('ROOT*','UNKNOWN*')
            if change == 'nonterminal': changed['source_query'] = changed['source_query'].replace('(p:P)', '(p:C:P)')
            if change == 'undirected': changed['source_query'] = changed['source_query'].replace(']->', ']-')
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'No metadata row bound'):
                materialized_row_bound(changed, altered)


class CsrCapacityBounds(unittest.TestCase):
    @staticmethod
    def native_capacity(degree):
        f32 = lambda value: struct.unpack('f', struct.pack('f', value))[0]
        return math.ceil(f32(f32(degree)*f32(1.2)))

    def test_all_small_degree_vectors_and_float_rounding_are_bounded(self):
        for vertices in range(1, 5):
            for degrees in itertools.product(range(7), repeat=vertices):
                with self.subTest(degrees=degrees):
                    actual = sum(self.native_capacity(d) for d in degrees)
                    self.assertGreaterEqual(adjacency_capacity_bound(sum(degrees), vertices), actual)
        self.assertEqual(self.native_capacity(25), 31)  # ceil(6*25/5) would be 30.
        for degree in (25, 10000001, 2**24+1, 2**30-1):
            self.assertGreaterEqual(adjacency_capacity_bound(degree, 1), self.native_capacity(degree))

    def test_skew_is_not_replaced_by_uniform_degree(self):
        degrees = [1, 9]
        actual = sum(self.native_capacity(d) for d in degrees)
        self.assertGreater(actual, uniform_adjacency_capacity(sum(degrees), len(degrees)))
        self.assertGreaterEqual(adjacency_capacity_bound(sum(degrees), len(degrees)), actual)

    def test_each_typed_branch_is_charged_its_possible_maximum(self):
        data = statistics({'A':10, 'B':10, 'C':10}, [])
        stats = Statistics(data)
        size = storage_bytes('derived_edge', [['A','B'],['C']], [], 50, stats,
            exact_empty_batch=True, row_bound={'unique_graph_keys':True})
        self.assertEqual([c['rows'] for c in size['components']], [50,50])
        self.assertEqual([c['outgoing_slots'] for c in size['components']], [140,140])
        self.assertTrue(all(not c['exact_empty_batch'] for c in size['components']))
        grouped = storage_bytes('derived_edge', [['A','B'],['C']], [], 1000, stats,
            exact_empty_batch=True, row_bound={'unique_graph_keys':True})
        self.assertEqual([c['rows'] for c in grouped['components']], [100,100])
        bag = storage_bytes('derived_edge', [['A','B'],['C']], [], 1000, stats,
            exact_empty_batch=True, row_bound={'unique_graph_keys':False})
        self.assertEqual([c['rows'] for c in bag['components']], [1000,1000])

    def test_reopen_degree_and_capacity_arrays_are_charged_upfront(self):
        data = statistics({'A':16080, 'B':11000}, [])
        size = storage_bytes('derived_edge', [['A'],['B']], [{'type':'INT64'}], 100,
            Statistics(data), internal_columns=[{'type':'INT64','role':'group_row_count'}])
        component = size['components'][0]
        arrays = component['adjacency_bytes'] - allocated(component['outgoing_slots']*16) - allocated(component['incoming_slots']*16) - 8192
        self.assertEqual(arrays, 2*allocated(vertex_capacity(16080)*4)+2*allocated(vertex_capacity(11000)*4))
        self.assertGreater(arrays, 2*allocated(16080*4)+2*allocated(11000*4))


if __name__ == '__main__':
    unittest.main()
