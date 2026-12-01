"""Private native FILL state is charged from metadata, never fitted footprints."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from myscripts.estimate_bi_index_costs import Statistics
from myscripts.index_native_storage_model import maintenance_layout, storage_bytes
from selection.budget import POLICY, estimate_candidates


def candidate(kind='vertex'):
    return {'id': 'I-count', 'definition_key': 'count', 'kind': 1,
            'source_query': 'MATCH (a:A)-[:R]->(b:B) RETURN ' +
                            ('a, COUNT(*)' if kind == 'vertex' else 'a, b, COUNT(*)'),
            'keys': ['a'] if kind == 'vertex' else ['a', 'b'],
            'nodes': [{'binding': 'a', 'labels': ['A']}, {'binding': 'b', 'labels': ['B']}],
            'columns': [{'kind': 1, 'type': 'INT64', 'distinct': False}],
            'storage': {'kind': kind, 'relationship_type': 'R'}}


def schema(relation):
    return {'schema': {'edge_types': [{'type_name': 'R', 'vertex_type_pair_relations': [
        {'source_vertex': 'A', 'destination_vertex': 'B', 'relation': relation}]}]}}


class FillStorageStates(unittest.TestCase):
    def setUp(self):
        self.statistics = {'vertex_type_statistics': [
            {'type_name': 'A', 'count': 16080}, {'type_name': 'B', 'count': 11000}],
            'edge_type_statistics': [{'type_name': 'R', 'vertex_type_pair_statistics': [
                {'source_vertex': 'A', 'destination_vertex': 'B', 'count': 5000}]}]}
        self.stats = Statistics(self.statistics)

    def test_public_positive_count_still_needs_independent_private_count(self):
        c = candidate()
        layout = maintenance_layout(c)
        self.assertEqual(layout['route'], 'canonical_aggregate')
        self.assertEqual(layout['internal_columns'], [{'type': 'INT64', 'role': 'group_row_count'}])
        size = storage_bytes('vertex', [['A']], c['columns'], 16080, self.stats,
                             internal_columns=layout['internal_columns'])
        # A has 20,100 reserved slots: each INT64 column occupies forty 4-KiB pages.
        self.assertEqual(size['components'][0]['internal_columns_bytes'], 163840)
        self.assertEqual(size['components'][0]['columns_bytes'], 327680)
        self.assertEqual(size['estimated_bytes'], 331776)

    def test_derived_count_splits_inline_value_when_private_state_is_added(self):
        c = candidate('derived_edge')
        before = storage_bytes('derived_edge', [['A'], ['B']], c['columns'], 5000, self.stats)
        layout = maintenance_layout(c)
        after = storage_bytes('derived_edge', [['A'], ['B']], c['columns'], 5000, self.stats,
                              internal_columns=layout['internal_columns'])
        # One INT64 value is inline in each CSR. A second private INT64 makes
        # the table unbundled: both public and private columns now exist.
        self.assertEqual(before['components'][0]['columns_bytes'], 0)
        self.assertEqual(after['components'][0]['columns_bytes'], 98304)
        self.assertEqual(after['components'][0]['internal_columns_bytes'], 49152)
        self.assertEqual(after['estimated_bytes'] - before['estimated_bytes'], 102400)
        self.assertEqual(after['components'][0]['adjacency_bytes'], before['components'][0]['adjacency_bytes'])

    def test_existing_edge_multiplicity_controls_binder_route(self):
        c = candidate('edge')
        for relation in ('ONE_TO_ONE', 'ONE_TO_MANY', 'MANY_TO_ONE'):
            with self.subTest(relation=relation):
                self.assertEqual(len(maintenance_layout(c, schema(relation))['internal_columns']), 1)
        self.assertEqual(maintenance_layout(c, schema('MANY_TO_MANY'))['internal_columns'], [])
        with self.assertRaisesRegex(ValueError, 'multiplicity'):
            maintenance_layout(c, {})

    def test_projection_mapping_stays_stateless_while_distinct_aggregate_recomputes(self):
        row = candidate('derived_edge')
        row['columns'] = []
        row['source_query'] = 'MATCH (a:A)-[:R]->(b:B) RETURN a,b'
        row['kind'] = 0
        self.assertEqual(maintenance_layout(row)['internal_columns'], [])
        distinct = candidate()
        distinct['source_query'] = distinct['source_query'].replace('COUNT(*)', 'COUNT(DISTINCT b)')
        distinct['columns'][0]['distinct'] = True
        self.assertEqual(maintenance_layout(distinct)['route'], 'source_recompute_distinct_aggregate')
        self.assertEqual(maintenance_layout(distinct)['internal_columns'],
                         [{'type': 'INT64', 'role': 'group_row_count'}])
        mapping = candidate()
        mapping.update(kind=4, source_query='MATCH (a:A)-[:R]->(b:B) RETURN DISTINCT a,b.id')
        mapping['columns'] = [{'kind': 5, 'type': 'INT64'}]
        self.assertEqual(maintenance_layout(mapping)['internal_columns'], [])

    def test_distinct_finalizer_aliases_keep_private_source_state(self):
        c = candidate('derived_edge')
        c['columns'][0]['distinct'] = True
        for source in (
                'MATCH (a:A)-[r:R]->(b:B) RETURN a,b,COUNT(DISTINCT b)',
                'MATCH (a:A)-[r:R*0..3]->(b:B) RETURN a,b,COUNT(DISTINCT b)',
                'MATCH (a:A)-[r:R]->(b:B) WITH a,b,COUNT(DISTINCT b) AS n '
                'RETURN a,b,n'):
            with self.subTest(source=source):
                c['source_query'] = source
                layout = maintenance_layout(c)
                self.assertEqual(layout['route'], 'source_recompute_distinct_aggregate')
                self.assertEqual(layout['internal_columns'], [{'type': 'INT64', 'role': 'group_row_count'}])
                self.assertEqual(layout['maintenance_strategy'], 'source_query_recompute')

    def test_public_boolean_presence_retains_binder_count_distinct_branch(self):
        c = candidate()
        c['storage']['presence_encoding'] = 'boolean'
        c['columns'][0]['distinct'] = True
        c['source_query'] = c['source_query'].replace('COUNT(*)', 'COUNT(DISTINCT b)')
        # Public BOOL is inspected before generic DISTINCT in the binder;
        # successful registration still requires its independent capability gate.
        self.assertEqual(maintenance_layout(c)['internal_columns'], [])
        c['source_query'] = c['source_query'].replace('COUNT(DISTINCT b)', 'SUM(DISTINCT b.score)')
        c['columns'][0].update(kind=3, expression=dict(kind=2, binding='b', name='score',
            children=[], type='INT64', nullable=False))
        self.assertEqual(maintenance_layout(c)['route'], 'source_recompute_sum_presence')
        self.assertEqual(maintenance_layout(c)['internal_columns'], [{'type': 'INT64', 'role': 'group_row_count'}])

    def test_distinct_presence_prices_each_typed_carriers_witness_count(self):
        c = candidate()
        c.update(kind=3, columns=[], source_query=
                 "MATCH (a:A:B)-[:R]->(b:B) WHERE b.name = 'China' RETURN DISTINCT a")
        c['nodes'][0]['labels'] = ['A', 'B']
        layout = maintenance_layout(c)
        self.assertEqual(layout['route'], 'distinct_node_presence')
        self.assertEqual(layout['internal_columns'], [{'type': 'INT64', 'role': 'group_row_count'}])
        size = storage_bytes('vertex', [['A', 'B']], [], 20000, self.stats,
                             presence=True, internal_columns=layout['internal_columns'])
        self.assertEqual([part['internal_columns_bytes'] for part in size['components']],
                         [163840, 110592])
        for before, after in (
                ('RETURN DISTINCT a', 'RETURN a'),
                ('RETURN DISTINCT a', 'RETURN DISTINCT b'),
                ('RETURN DISTINCT a', 'RETURN DISTINCT a LIMIT 1'),
                ('MATCH (a:A:B)', 'OPTIONAL MATCH (a:A:B)'),
                ('[:R]', '[:R*1..2]'),
                ("WHERE b.name = 'China'", 'MATCH (b)-[:R]->(a)')):
            with self.subTest(after=after):
                changed = dict(c, source_query=c['source_query'].replace(before, after))
                self.assertEqual(maintenance_layout(changed)['internal_columns'], [])

    def test_directed_edge_identity_count_prices_private_state_without_unique_pairs(self):
        c = candidate('derived_edge')
        c['source_query'] = ('MATCH (a:A)-[r:R]->(b:B) WHERE b.name = \'China\' '
                             'RETURN a,b,COUNT(DISTINCT r)')
        c['columns'][0]['distinct'] = True
        self.assertEqual(maintenance_layout(c)['route'], 'canonical_aggregate')
        self.assertEqual(len(maintenance_layout(c)['internal_columns']), 1)
        for before, after in (
                ('COUNT(DISTINCT r)', 'COUNT(DISTINCT b)'),
                ('-[r:R]->', '-[r:R]-'),
                ('-[r:R]->', '-[r:R*1..2]->'),
                ('MATCH (a:A)', 'OPTIONAL MATCH (a:A)'),
                ('RETURN a,b,', 'RETURN a,a,'),
                ('RETURN a,b,', 'MATCH (b)-[:R]->(a) RETURN a,b,'),
                ("WHERE b.name = 'China'", 'WHERE EXISTS { MATCH (a)-[:R]->(b) }')):
            with self.subTest(after=after):
                changed = dict(c, source_query=c['source_query'].replace(before, after))
                # These fall outside the one-edge COUNT(*) normalization.
                # The distinct aggregate uses private source state even if
                # another independent registration guard rejects the shape.
                self.assertEqual(maintenance_layout(changed)['route'], 'source_recompute_distinct_aggregate')
                self.assertEqual(maintenance_layout(changed)['internal_columns'],
                                 [{'type': 'INT64', 'role': 'group_row_count'}])

    def test_inline_property_filters_keep_presence_and_edge_identity_states(self):
        presence = candidate()
        presence.update(kind=3, columns=[], source_query=
                        'MATCH (a:A {id:1})-[r:R {score:2}]->(b:B) RETURN DISTINCT a')
        self.assertEqual(len(maintenance_layout(presence)['internal_columns']), 1)
        count = candidate('derived_edge')
        count['columns'][0]['distinct'] = True
        count['source_query'] = ('MATCH (a:A {id:1})-[r:R {score:2}]->(b:B) '
                                 'RETURN a,b,COUNT(DISTINCT r)')
        self.assertEqual(len(maintenance_layout(count)['internal_columns']), 1)
        count['source_query'] = count['source_query'].replace(
            'RETURN', 'WHERE EXISTS { MATCH(a)-[:R]->(b) } RETURN')
        self.assertEqual(maintenance_layout(count)['route'], 'source_recompute_distinct_aggregate')
        self.assertEqual(maintenance_layout(count)['internal_columns'],
                         [{'type': 'INT64', 'role': 'group_row_count'}])

    def test_flattened_count_sum_and_presence_each_have_their_own_columns(self):
        c = candidate()
        c.update(kind=5, definition_key='COUNT_SUM_PARTITION:proved_identity_group_chain',
                 source_query='MATCH (a:A)-[:R]->(b:B) WHERE NOT EXISTS { MATCH(a)-[:S]->(b) } '
                              'WITH b,COUNT(*) AS paths MATCH (b)-[:T]->(x:A) '
                              'WITH b AS owner,SUM(paths) AS n RETURN owner,n')
        c['keys'] = ['owner']
        c['nodes'] = [{'binding': 'owner', 'labels': ['B']}]
        c['columns'][0]['kind'] = 0
        layout = maintenance_layout(c)
        self.assertEqual(layout['route'], 'flattened_count_pipeline')
        size = storage_bytes('vertex', [['B']], c['columns'], 11000, self.stats,
                             presence=True, internal_columns=layout['internal_columns'])
        # 13,750 reserved slots: two INT64 columns, one BOOL; two explicit ALTERs.
        self.assertEqual(size['components'][0]['internal_columns_bytes'], 110592)
        self.assertEqual(size['components'][0]['columns_bytes'], 237568)
        self.assertEqual(size['estimated_bytes'] - 4096 + 8192, 245760)
        c['source_query'] = c['source_query'].replace('WHERE NOT EXISTS { MATCH(a)-[:S]->(b) }', '')
        self.assertEqual(maintenance_layout(c)['internal_columns'], layout['internal_columns'])

    def test_canonical_sum_has_private_count_but_legacy_affine_value_does_not(self):
        c = candidate('derived_edge')
        expression = {'kind': 2, 'type': 'INT64', 'binding': 'b', 'name': 'x',
                      'cypher': 'b.x', 'children': []}
        c['source_query'] = c['source_query'].replace('COUNT(*)', 'SUM(b.x)')
        c['columns'] = [{'kind': 3, 'type': 'INT64', 'expression': expression}]
        self.assertEqual(len(maintenance_layout(c)['internal_columns']), 1)
        c['columns'][0]['expression'] = {'kind': 4, 'name': '*', 'type': 'INT64',
            'children': [expression, {'kind': 0, 'type': 'INT64', 'cypher': '2'}]}
        c['source_query'] = c['source_query'].replace('SUM(b.x)', 'SUM(b.x*2)')
        self.assertEqual(maintenance_layout(c)['internal_columns'], [])

    def test_count_prefix_alias_projection_uses_flattened_private_state(self):
        c = candidate()
        c.update(kind=5, definition_key='PREFIX:identity_group_count',
                 source_query='MATCH (a:A)-[:R]->(b:B) '
                              'WHERE NOT EXISTS { MATCH (a)-[:S]->(b) } '
                              'WITH a AS out,COUNT(*) AS n,a AS owner '
                              'RETURN owner AS key_0,n AS value_0')
        c['keys'] = ['key_0']
        c['nodes'] = [{'binding': 'key_0', 'labels': ['A']}]
        c['columns'][0]['kind'] = 0
        layout = maintenance_layout(c)
        self.assertEqual(layout['route'], 'flattened_count_pipeline')
        size = storage_bytes('vertex', [['A']], c['columns'], 16080, self.stats,
                             presence=True, internal_columns=layout['internal_columns'])
        self.assertEqual(size['components'][0]['internal_columns_bytes'], 163840)
        for original, replacement in (
                ('WITH a AS out', 'WITH DISTINCT a AS out'),
                ('WITH a AS out', 'WITH b AS out'),
                ('RETURN owner AS key_0', 'WHERE n > 0 RETURN owner AS key_0'),
                ('RETURN owner AS key_0', 'MATCH (owner)-[:S]->(x) RETURN owner AS key_0'),
                ('COUNT(*)', 'COUNT(DISTINCT b)')):
            with self.subTest(replacement=replacement):
                changed = dict(c, source_query=c['source_query'].replace(original, replacement))
                self.assertEqual(maintenance_layout(changed)['internal_columns'], [])

    def test_typed_label_count_branches_each_keep_private_state(self):
        c = candidate()
        c['nodes'][0]['labels'] = ['A', 'B']
        c['source_query'] = c['source_query'].replace('(a:A)', '(a:A:B)')
        layout = maintenance_layout(c)
        self.assertEqual(layout['route'], 'canonical_typed_label_aggregate')
        self.assertEqual(layout['internal_columns'], [{'type': 'INT64', 'role': 'group_row_count'}])
        size = storage_bytes('vertex', [['A', 'B']], c['columns'], 20000, self.stats,
                             internal_columns=layout['internal_columns'])
        self.assertEqual([x['internal_columns_bytes'] for x in size['components']],
                         [163840, 110592])
        c['source_query'] = c['source_query'].replace(
            'RETURN', 'WHERE NOT EXISTS { MATCH (a)-[:S]->(b) } RETURN')
        self.assertEqual(maintenance_layout(c), layout)

    def test_typed_derived_count_and_signed_sum_normalize(self):
        c = candidate('derived_edge')
        c['nodes'][0]['labels'] = ['A', 'B']
        c['source_query'] = c['source_query'].replace('(a:A)', '(a:A:B)')
        self.assertEqual(len(maintenance_layout(c)['internal_columns']), 1)
        c['source_query'] = c['source_query'].replace('COUNT(*)', 'SUM(b.x)')
        c['columns'] = [{'kind': 3, 'type': 'INT64', 'expression': {
            'kind': 2, 'type': 'INT64', 'binding': 'b', 'name': 'x'}}]
        self.assertEqual(maintenance_layout(c)['route'], 'canonical_typed_label_aggregate')
        c['columns'][0]['type'] = 'DOUBLE'
        self.assertEqual(maintenance_layout(c)['internal_columns'], [])

    def test_typed_presence_and_multistage_wrappers_still_use_compatibility(self):
        c = candidate()
        c['nodes'][0]['labels'] = ['A', 'B']
        c['storage']['presence_encoding'] = 'boolean'
        self.assertEqual(maintenance_layout(c)['route'], 'workload_typed_label_split')
        self.assertEqual(maintenance_layout(c)['internal_columns'], [])
        c['storage'].pop('presence_encoding')
        c['source_query'] = 'MATCH (a:A:B)-[:R]->(b:B) WITH a,COUNT(*) AS n RETURN a,n'
        self.assertEqual(maintenance_layout(c)['internal_columns'], [])

    def test_unfiltered_count_node_pipeline_and_derived_carrier_get_private_state(self):
        for kind in ('vertex', 'derived_edge'):
            with self.subTest(kind=kind):
                c = candidate(kind)
                keys = 'a' if kind == 'vertex' else 'a,b'
                c['kind'] = 5
                c['source_query'] = ('MATCH (a:A)-[:R]->(b:B) WITH ' + keys +
                                     ',COUNT(b) AS n RETURN ' + keys + ',n')
                self.assertEqual(maintenance_layout(c)['route'], 'flattened_count_pipeline')
                self.assertEqual(len(maintenance_layout(c)['internal_columns']), 1)
                c['source_query'] = c['source_query'].replace('COUNT(b)', 'COUNT(b.nullable)')
                self.assertEqual(maintenance_layout(c)['internal_columns'], [])

    def test_forced_boolean_presence_count_uses_independent_state_without_exists(self):
        c = candidate()
        c['storage']['presence_encoding'] = 'boolean'
        c['source_query'] = c['source_query'].replace('COUNT(*)', 'COUNT(b)')
        self.assertEqual(maintenance_layout(c)['route'], 'flattened_count_presence')
        self.assertEqual(len(maintenance_layout(c)['internal_columns']), 1)
        c['source_query'] = c['source_query'].replace('COUNT(b)', 'COUNT(b.nullable)')
        self.assertEqual(maintenance_layout(c)['internal_columns'], [])

    def test_boolean_presence_computed_finalizers_price_source_recompute_state(self):
        for value in ('MAX(n)', 'MIN(n)', '1.0 / (n + 1.0)',
                      'CASE WHEN n > 1 THEN n ELSE 0 END', 'CAST(n AS DOUBLE)'):
            with self.subTest(value=value):
                c = candidate('edge')
                c.update(kind=5, source_query='MATCH (a:A)-[:R]->(b:B) '
                    'WITH a,b,COUNT(*) AS n WITH a AS aa,b AS bb,' + value +
                    ' AS result RETURN aa AS a,bb AS b,result')
                layout = maintenance_layout(c)
                self.assertEqual(layout['route'], 'source_recompute_computed_presence')
                self.assertEqual(layout['internal_columns'],
                                 [{'type':'INT64','role':'group_row_count'}])
                before = storage_bytes('edge', [['A'],['B']], c['columns'], 5000, self.stats,
                                       relationship='R', presence=True)
                after = storage_bytes('edge', [['A'],['B']], c['columns'], 5000, self.stats,
                    relationship='R', presence=True, internal_columns=layout['internal_columns'])
                self.assertGreater(after['estimated_bytes'], before['estimated_bytes'])

    def test_computed_presence_rule_does_not_change_bare_count_or_property_routes(self):
        for value in ('COUNT(*)', 'b.id'):
            with self.subTest(value=value):
                c = candidate('edge')
                c['kind'] = 5
                c['source_query'] = ('MATCH (a:A)-[:R]->(b:B) WITH a,b,' + value +
                                     ' AS result RETURN a,b,result')
                self.assertEqual(maintenance_layout(c)['internal_columns'], [])

    def test_sum_presence_prices_private_group_state_and_full_source_maintenance(self):
        for kind in ('vertex', 'edge'):
            for aliases in (False, True):
                with self.subTest(kind=kind, aliases=aliases):
                    c = candidate(kind)
                    keys = 'a' if kind == 'vertex' else 'a,b'
                    c['source_query'] = 'MATCH (a:A)-[:R]->(b:B) ' + (
                        'WITH ' + keys + ',SUM(b.id) AS n RETURN ' + keys + ',n' if aliases else
                        'RETURN ' + keys + ',SUM(b.id)')
                    c['columns'] = [{'kind':3, 'type':'INT64', 'expression':
                        {'kind':2, 'type':'INT64', 'binding':'b', 'name':'id'}}]
                    layout = maintenance_layout(c, schema('MANY_TO_MANY'))
                    self.assertEqual(layout['route'], 'source_recompute_sum_presence')
                    self.assertEqual(layout['internal_columns'], [{'type':'INT64','role':'group_row_count'}])
                    self.assertEqual(layout['maintenance_strategy'], 'source_query_recompute')
                    args = dict(relationship='R') if kind == 'edge' else {}
                    domains = [['A']] if kind == 'vertex' else [['A'], ['B']]
                    before = storage_bytes(kind, domains, c['columns'], 5000, self.stats,
                                           presence=True, **args)
                    after = storage_bytes(kind, domains, c['columns'], 5000, self.stats,
                        presence=True, internal_columns=layout['internal_columns'], **args)
                    self.assertGreater(after['estimated_bytes'], before['estimated_bytes'])

    def test_sum_of_count_keeps_its_separately_proved_private_count_route(self):
        c = candidate()
        c.update(kind=5, source_query='MATCH (a:A)-[:R]->(b:B) WITH a,b,COUNT(*) AS n '
            'WITH a,SUM(n) AS total RETURN a,total')
        self.assertEqual(maintenance_layout(c)['route'], 'flattened_count_pipeline')
        self.assertEqual(len(maintenance_layout(c)['internal_columns']), 1)

    def test_min_max_private_state_is_required_even_when_count_supplies_presence(self):
        c = candidate()
        c['source_query'] = 'MATCH (a:A)-[:R]->(b:B) RETURN a,COUNT(*),MAX(b.id)'
        c['columns'].append({'kind':4,'type':'INT64','distinct':False})
        layout = maintenance_layout(c)
        self.assertEqual(layout['route'], 'source_recompute_min_max')
        self.assertEqual(layout['internal_columns'], [{'type':'INT64','role':'group_row_count'}])

    def test_derived_property_projection_prices_private_state_but_boolean_presence_does_not(self):
        c = candidate('derived_edge')
        c['columns'] = [{'kind':0,'type':'INT64','distinct':False}]
        c['source_query'] = ('MATCH (a:A)-[:R]->(b:B) WITH a,b,b.id AS scalar '
                             'RETURN a,b,scalar')
        layout = maintenance_layout(c)
        self.assertEqual(layout['route'], 'source_recompute_property_projection')
        self.assertEqual(layout['internal_columns'], [{'type':'INT64','role':'group_row_count'}])
        # Existing-edge rendering adds a public BOOL and therefore selects
        # the binder's native functional projection route before PROPERTY.
        c['storage']['kind'] = 'edge'
        self.assertEqual(maintenance_layout(c)['internal_columns'], [])
        c = candidate()
        c['source_query'] = 'MATCH (a:A)-[:R]->(b:B) RETURN a,COUNT(*),a.id'
        c['columns'].append({'kind':0,'type':'INT64','distinct':False})
        self.assertEqual(maintenance_layout(c)['route'], 'source_recompute_property_projection')

    def test_pipeline_requires_structural_proof_instead_of_definition_key(self):
        c = candidate()
        c.update(kind=5, definition_key='COUNT_SUM_PARTITION:untrusted_certificate',
                 source_query='MATCH (a:A)-[:R]->(b:B) WITH a,b,COUNT(*) AS n '
                              'WITH a,SUM(n) AS total RETURN a,total')
        self.assertEqual(len(maintenance_layout(c)['internal_columns']), 1)
        for original, replacement in (
                ('SUM(n)', 'SUM(b.x)'),
                ('WITH a,b,COUNT', 'WITH DISTINCT a,b,COUNT'),
                ('WITH a,SUM', 'WITH a,b,SUM'),
                ('WITH a,SUM', 'WHERE n > 0 WITH a,SUM'),
                ('MATCH (a:A)', 'OPTIONAL MATCH (a:A)'),
                ('[:R]', '[:R*1..]'),
                ('RETURN a,total', 'MATCH (a)-[:S]->(x:B) RETURN a,total'),
                ('RETURN a,total', 'RETURN a,total LIMIT 1')):
            with self.subTest(replacement=replacement):
                changed = dict(c, source_query=c['source_query'].replace(original, replacement))
                expected = ([{'type':'INT64','role':'group_row_count'}]
                            if replacement == 'SUM(b.x)' else [])
                self.assertEqual(maintenance_layout(changed)['internal_columns'], expected)

    def test_budget_admission_prices_hidden_state_without_ddl_or_source_execution(self):
        c = candidate()
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            statistics = folder / 'statistics.json'
            statistics.write_text(json.dumps(self.statistics))
            probe_result = {'complete': True, 'executes_queries': False, 'queries': [{
                'id': 'candidate:I-count', 'ok': True,
                'columns': [{'type': 'NODE'}, {'type': 'INT64'}]}]}
            with patch('selection.budget.run_probe', return_value=probe_result) as probe, \
                 patch('selection.budget.estimate_plan', return_value={'rows': 16080}):
                sizes = estimate_candidates({'input': {'queries': []}, 'candidates': [c]},
                    folder / 'schema.yaml', statistics, folder / 'probe', folder)
            self.assertNotIn('database_path', probe.call_args.args[1])
            size = sizes[c['id']]
            self.assertEqual(size['estimated_bytes'], 331776)
            self.assertEqual(size['row_width_assumptions']['internal_state_bytes'], 8)
            self.assertEqual(size['physical_estimate']['shared_catalog_reserve_bytes'], 4096)
            self.assertFalse(size['is_proven_bound'])
            self.assertFalse(size['maintenance_layout']['uses_measured_storage'])
            self.assertEqual(POLICY, 'metadata_storage_budget_admission_v6_transactional_fill_capacity')


if __name__ == '__main__':
    unittest.main()
