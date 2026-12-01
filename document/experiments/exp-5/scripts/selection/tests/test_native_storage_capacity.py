"""Source-derived FILL allocation bounds across transactional and DDL routes."""
import copy
import itertools
import unittest

from myscripts.estimate_bi_index_costs import Statistics
from myscripts.estimate_native_index_costs import estimate_native_storage
from myscripts.index_native_storage_model import (
    adjacency_capacity_bound, allocated, edge_capacity, storage_bytes,
    transactional_adjacency_capacity_bound, transactional_edge_capacity,
)
from selection.budget import price_candidate_storage


def statistics(a=4096, b=4096, edges=4096):
    return {'vertex_type_statistics': [{'type_name':'A', 'count':a}, {'type_name':'B', 'count':b}],
            'edge_type_statistics':[{'type_name':'R', 'vertex_type_pair_statistics':[
                {'source_vertex':'A', 'destination_vertex':'B', 'count':edges}]}]}


def schema(properties):
    return {'schema':{'edge_types':[{'type_name':'R',
        'properties':[{'property_name': 'original_' + str(i), 'property_type':value}
                      for i,value in enumerate(properties)],
        'vertex_type_pair_relations':[{'source_vertex':'A', 'destination_vertex':'B',
                                       'relation':'MANY_TO_MANY'}]}]}}


INT64 = {'primitive_type':'DT_SIGNED_INT64'}
DOUBLE = {'primitive_type':'DT_DOUBLE'}
PRIVATE = [{'type':'INT64','role':'group_row_count'}]


def source_recomputed_edge():
    return {'id':'aggregate', 'definition_key':'aggregate', 'kind':1, 'keys':['a','b'],
        'source_query':'MATCH (a:A)-[:R]->(b:B) RETURN a,b,SUM(b.value)',
        'nodes':[{'binding':'a','labels':['A']},{'binding':'b','labels':['B']}],
        'columns':[{'kind':3,'type':'INT64','expression':
                    {'kind':2,'type':'INT64','binding':'b','name':'value'}}],
        'storage':{'kind':'edge','relationship_type':'R'}}


class TransactionalAllocationBounds(unittest.TestCase):
    @staticmethod
    def insert_degree(degree):
        # Independent small state machine for the C++ put_edge growth path,
        # including sparse first-touch lists and multiple parallel edges.
        size = capacity = 0
        for _ in range(degree):
            if size == capacity:
                capacity = max(8, capacity + capacity // 2)
            size += 1
        return capacity

    def test_sparse_first_touch_invalidates_old_exact_and_bulk_assumptions(self):
        rows = vertices = 4096
        actual_slots = sum(self.insert_degree(1) for _ in range(vertices))
        self.assertEqual(actual_slots, 32768)
        self.assertLess(rows, actual_slots)
        self.assertLess(adjacency_capacity_bound(rows, vertices), actual_slots)
        self.assertEqual(transactional_adjacency_capacity_bound(rows, vertices), actual_slots)

    def test_all_small_skews_zero_degree_vertices_and_parallel_edges(self):
        for vertices in range(1,5):
            for degrees in itertools.product((0,1,2,8,9,12,13,18,19,28), repeat=vertices):
                actual = sum(self.insert_degree(d) for d in degrees)
                bound = transactional_adjacency_capacity_bound(sum(degrees), vertices)
                self.assertGreaterEqual(bound, actual, degrees)
        self.assertEqual(transactional_adjacency_capacity_bound(0, 4096), 0)

    def test_every_single_vertex_growth_threshold_and_integer_large_bound(self):
        capacity = 8
        while capacity < 2**30:
            # Just crossing a capacity threshold is the largest amplification.
            next_capacity = capacity + capacity // 2
            self.assertGreaterEqual(transactional_adjacency_capacity_bound(capacity+1, 1), next_capacity)
            capacity = next_capacity
        rows = 10**30
        self.assertEqual(transactional_adjacency_capacity_bound(rows, 1), (3*rows+13)//2)

    def test_column_growth_and_reopen_are_both_charged(self):
        # AddEdge's 4096 -> 5120 -> 6400 sequence differs from Open's 6/5.
        self.assertEqual(transactional_edge_capacity(0), 4096)
        self.assertEqual(transactional_edge_capacity(4096), 4916)
        self.assertEqual(transactional_edge_capacity(4097), 5120)
        self.assertEqual(transactional_edge_capacity(5120), 6144)
        self.assertEqual(transactional_edge_capacity(5121), 6400)
        self.assertGreater(transactional_edge_capacity(5121), edge_capacity(5121))
        # Source row upper bounds must remain safe at all growth boundaries.
        previous = 0
        for rows in range(0,20001):
            current = transactional_edge_capacity(rows)
            self.assertGreaterEqual(current, previous)
            self.assertGreaterEqual(current, edge_capacity(rows))
            previous = current


class NativeStorageRoutes(unittest.TestCase):
    def setUp(self):
        self.stats = Statistics(statistics())

    def size(self, fields, **kwargs):
        return storage_bytes('derived_edge', [['A'],['B']], [{'type':f} for f in fields],
                             4096, self.stats, **kwargs)

    def test_property_free_ap_fill_does_not_obey_old_exact_reserve_hint(self):
        old_hint = self.size([], exact_empty_batch=True)
        ordinary = self.size([])
        self.assertEqual(old_hint['estimated_bytes'], ordinary['estimated_bytes'])
        part = old_hint['components'][0]
        self.assertEqual(part['outgoing_slots'], 32768)
        self.assertEqual(part['incoming_slots'], 32768)
        self.assertEqual(part['columns_bytes'], 0)
        self.assertEqual(part['neighbor_record_bytes'], 8)
        self.assertEqual(part['capacity_route'], 'transactional_fresh_bundled_empty')
        self.assertFalse(part['exact_empty_batch'])
        self.assertTrue(old_hint['legacy_exact_empty_batch_hint_ignored'])

    def test_single_primitive_values_live_in_both_csrs(self):
        for typ, width in [('BOOL',12),('INT32',12),('FLOAT',12),('INT64',16),('DOUBLE',16)]:
            with self.subTest(typ=typ):
                part = self.size([typ])['components'][0]
                self.assertTrue(part['bundled'])
                self.assertEqual(part['neighbor_record_bytes'], width)
                self.assertEqual(part['columns_bytes'], 0)
                self.assertEqual(part['statistics_file_bytes'], 0)

    def test_private_column_precedes_fresh_rows_and_keeps_transactional_growth(self):
        result = self.size(['INT64'], internal_columns=PRIVATE)
        part = result['components'][0]
        self.assertEqual(part['capacity_route'], 'transactional_fresh_unbundled')
        self.assertEqual(part['outgoing_slots'], 32768)
        self.assertEqual(part['columns_bytes'], 2*allocated(4916*8))
        self.assertEqual(part['internal_columns_bytes'], allocated(4916*8))
        self.assertEqual(part['statistics_file_bytes'], 4096)
        self.assertEqual(result['estimated_bytes'], part['columns_bytes'] + part['adjacency_bytes'] + 8192)

    def test_string_is_unbundled_even_without_private_columns(self):
        part = self.size(['STRING'])['components'][0]
        self.assertFalse(part['bundled'])
        self.assertEqual(part['columns_bytes'], allocated(4916*8)+allocated(4916*32)+4096)

    def test_hypothetical_new_rel_is_never_treated_as_an_existing_carrier(self):
        hypothetical = schema([INT64, DOUBLE])
        self.assertEqual(self.size(['INT64'], schema=hypothetical), self.size(['INT64']))

    def test_existing_inline_value_moves_to_column_on_private_property_addition(self):
        result = storage_bytes('edge', [['A'],['B']], [{'type':'INT64'}], 4096,
                               self.stats, relationship='R', schema=schema([INT64]),
                               internal_columns=PRIVATE)
        part = result['components'][0]
        self.assertEqual(part['capacity_route'], 'existing_bundled_bulk_rebuild')
        self.assertEqual(part['capacity'], edge_capacity(4096))
        self.assertEqual(part['outgoing_slots'], adjacency_capacity_bound(4096,4096))
        self.assertLess(part['outgoing_slots'], transactional_adjacency_capacity_bound(4096,4096))
        self.assertEqual(part['columns_bytes'], 3*allocated(4916*8))
        self.assertEqual(part['moved_source_columns_bytes'], allocated(4916*8))
        self.assertEqual(part['internal_columns_bytes'], allocated(4916*8))
        self.assertEqual(part['statistics_file_bytes'], 4096)

    def test_empty_existing_carrier_adds_inline_value_by_bulk_rebuild(self):
        part = storage_bytes('edge', [['A'],['B']], [{'type':'INT64'}], 4096,
                             self.stats, relationship='R', schema=schema([]))['components'][0]
        self.assertTrue(part['bundled'])
        self.assertEqual(part['columns_bytes'], 0)
        self.assertEqual(part['neighbor_record_bytes'], 16)
        self.assertGreater(part['adjacency_bytes'], 0)
        self.assertEqual(part['statistics_file_bytes'], 0)

    def test_existing_unbundled_carrier_only_allocates_added_columns(self):
        for original in ([INT64, DOUBLE], [{'string':{'long_text':''}}]):
            with self.subTest(original=original):
                part = storage_bytes('edge', [['A'],['B']], [{'type':'DOUBLE'}], 4096,
                                     self.stats, relationship='R', schema=schema(original),
                                     presence=True, internal_columns=PRIVATE)['components'][0]
                self.assertEqual(part['capacity_route'], 'existing_unbundled_columns')
                self.assertEqual(part['columns_bytes'], 2*allocated(4916*8)+allocated(4916))
                self.assertNotIn('adjacency_bytes', part)
                self.assertNotIn('moved_source_columns_bytes', part)

    def test_unknown_source_layout_is_explicitly_conservative(self):
        known = storage_bytes('edge', [['A'],['B']], [{'type':'DOUBLE'}], 4096,
                              self.stats, relationship='R', schema=schema([INT64]))
        unknown = storage_bytes('edge', [['A'],['B']], [{'type':'DOUBLE'}], 4096,
                                self.stats, relationship='R')
        self.assertGreaterEqual(unknown['estimated_bytes'], known['estimated_bytes'])
        self.assertEqual(unknown['components'][0]['source_schema_evidence'], 'unknown')

    def test_existing_single_csr_conversion_covers_sparse_reserved_vertex_slots(self):
        data = Statistics(statistics(a=20000, b=40000, edges=1))
        original = schema([])
        original['schema']['edge_types'][0]['vertex_type_pair_relations'][0]['relation'] = 'MANY_TO_ONE'
        result = storage_bytes('edge', [['A'],['B']], [{'type':'INT64'}], 1,
                               data, relationship='R', schema=original)
        part = result['components'][0]
        self.assertEqual(part['csr_strategies'], ['single','multiple'])
        self.assertEqual(part['outgoing_slots'], 25000)
        self.assertEqual(part['incoming_slots'], adjacency_capacity_bound(1,40000))
        self.assertGreaterEqual(part['adjacency_bytes'], allocated(25000*16)-allocated(20000*8))
        original['schema']['edge_types'][0]['vertex_type_pair_relations'][0]['relation'] = 'ONE_TO_MANY'
        reverse = storage_bytes('edge', [['A'],['B']], [{'type':'INT64'}], 1,
                                data, relationship='R', schema=original)['components'][0]
        self.assertEqual(reverse['csr_strategies'], ['multiple','single'])
        self.assertEqual(reverse['incoming_slots'], 50000)

    def test_prepared_augmented_schema_controls_both_price_entry_points(self):
        # The common runtime adds three original SET target properties before
        # any candidate. They prove the carrier is already unbundled. The raw
        # one-property baseline must not be reused to charge that conversion.
        source = schema([INT64])
        prepared = schema([INT64,DOUBLE,DOUBLE,DOUBLE])
        candidate = source_recomputed_edge()
        raw = statistics()
        original = copy.deepcopy(prepared)
        admitted = price_candidate_storage(candidate, {'rows':4096}, raw, prepared)
        native = estimate_native_storage(candidate, {'rows':4096}, Statistics(raw), prepared)
        # Admission separately records a proven carrier-row bound; the point
        # estimator's physical allocation must agree on the same carrier.
        self.assertEqual(admitted['physical_estimate']['components'], native['physical_estimate']['components'])
        self.assertEqual(admitted['estimated_bytes'], native['estimated_bytes'])
        self.assertEqual(admitted['physical_estimate']['components'][0]['capacity_route'], 'existing_unbundled_columns')
        raw_baseline = price_candidate_storage(candidate, {'rows':4096}, raw, source)
        self.assertGreater(raw_baseline['estimated_bytes'], admitted['estimated_bytes'])
        self.assertEqual(prepared, original)


if __name__ == '__main__':
    unittest.main()
