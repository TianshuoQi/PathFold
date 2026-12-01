import copy
import unittest

from selection.generated_costs import (batch_costs, catalog_fills, materialized_view_ids,
                                       price_batches, pricing_batches)
from myscripts.index_cost_preparation import cost_job


class IndependentMetadataPricingTests(unittest.TestCase):
    def test_materialized_candidates_require_complete_observations(self):
        base = {'schema': {'vertex_types': [{'type_name': 'Person'}]}}
        source = dict(vertex_type_statistics=[dict(type_name='Person', count=4)],
                      edge_type_statistics=[])
        observed = copy.deepcopy(source)
        observed['edge_type_statistics'] = [dict(type_name='IVF', vertex_type_pair_statistics=[
            dict(source_vertex='Person', destination_vertex='Person', count=0)])]
        observed['property_statistics'] = dict(properties=[
            dict(vertex_type='Person', property='country', complete=True),
            dict(vertex_type='Person', property='present', complete=False),
        ])
        candidates = {cid: dict(storage=dict(kind=kind))
                      for cid, kind in [('a', 'vertex'), ('b', 'derived_edge')]}
        builds = {
            'a': dict(branches=[dict(target='Person', value_columns=['country'],
                                     presence_column='present')]),
            'b': dict(branches=[dict(target='IVF', labels=['Person', 'Person'], value_columns=[])]),
        }
        self.assertEqual(materialized_view_ids(base, source, observed, candidates, builds), {'b'})
        observed['property_statistics']['properties'][1]['complete'] = True
        self.assertEqual(materialized_view_ids(base, source, observed, candidates, builds), {'a', 'b'})
        observed['vertex_type_statistics'][0]['count'] = 5
        with self.assertRaisesRegex(ValueError, 'base graph cardinalities'):
            materialized_view_ids(base, source, observed, candidates, builds)

    def test_each_materialized_batch_has_exactly_its_required_view_scope(self):
        jobs = [dict(id=i) for i in ('baseline:q', 'single', 'joint', 'mixed', 'single-again')]
        records = {name: dict(requires=views) for name, views in [
            ('single', ['a']), ('joint', ['b', 'a']), ('mixed', ['a', 'unbuilt']),
            ('single-again', ['a']),
        ]}
        batches = pricing_batches(jobs, records, 4, {'a', 'b', 'unrelated'})
        self.assertEqual([(scope, [j['id'] for j in batch]) for scope, batch in batches], [
            ((), ['baseline:q']), (('a',), ['single', 'single-again']),
            (('a', 'b'), ['joint']), (None, ['mixed']),
        ])

    def test_invalid_price_does_not_launch_the_remaining_metadata_queue(self):
        started = []

        def batch(number, chunk):
            started.append(number)
            raise ValueError('unsupported execution work')

        with self.assertRaisesRegex(ValueError, 'unsupported execution work'):
            price_batches(list(range(1000)), batch, workers=1)
        self.assertEqual(started, [0])

    def test_bounded_pricing_still_collects_each_complete_batch_once(self):
        started = []

        def batch(number, chunk):
            started.append(number)
            return {str(number): {'work': sum(chunk)}}

        batches = [[value, value + 1] for value in range(19)]
        self.assertEqual(price_batches(batches, batch, workers=3),
                         {str(i): {'work': sum(chunk)} for i, chunk in enumerate(batches)})
        self.assertEqual(sorted(started), list(range(len(batches))))

    def test_catalog_input_contains_only_source_definitions(self):
        self.assertEqual(catalog_fills({'i': {'commands': ['', 'CREATE REL TABLE R(FROM A TO B)',
            'FILL R WITH MATCH(a:A),(b:B) RETURN a,b', 'RETURN 100']}}),
            ['FILL R WITH MATCH(a:A),(b:B) RETURN a,b'])
        with self.assertRaisesRegex(ValueError, 'no FILL'):
            catalog_fills({'i': {'commands': ['CREATE NODE TABLE X(id INT64, PRIMARY KEY(id))']}})

    def test_accepted_prices_require_read_only_no_search_and_exact_catalog_metadata(self):
        jobs = [cost_job(dict(id='q', cypher='RETURN 1', wire_columns=True))]
        fills = ['FILL R WITH MATCH(a:A),(b:B) RETURN a,b']
        raw = dict(complete=True, executes_queries=False, uses_fill_rewriter=False,
            implicit_rewrite_disabled=True, executes_fills=False, catalog_fills=fills,
            registered_catalog_entries=['i'], queries=[dict(id='q', ok=True,
                logical_plan_stage='execution_preparation',
                execution_cost=dict(model='execution-work-v2', unit='estimated_execution_work',
                    stage='execution_preparation', supported=True, work=12),
                index_rewrite_search=dict(compared=False, alternatives=0, failures=0),
                wire_column_source='GResultSchema_alias_contract', wire_columns=[dict(name='x', type='INT64')])])
        self.assertEqual(batch_costs(jobs, raw, fills=fills)['q']['work'], 12)
        mutations = [lambda r: r.update(executes_queries=True),
                     lambda r: r.update(executes_fills=True),
                     lambda r: r.update(implicit_rewrite_disabled=False),
                     lambda r: r.update(catalog_fills=[]),
                     lambda r: r.update(registered_catalog_entries=[]),
                     lambda r: r.update(database_path='/some/database'),
                     lambda r: r['queries'][0]['index_rewrite_search'].update(alternatives=1),
                     lambda r: r['queries'][0]['index_rewrite_search'].update(failures=1)]
        for change in mutations:
            modified = copy.deepcopy(raw)
            change(modified)
            with self.assertRaises(ValueError):
                batch_costs(jobs, modified, fills=fills)


if __name__ == '__main__':
    unittest.main()
