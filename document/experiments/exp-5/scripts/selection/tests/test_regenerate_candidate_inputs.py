"""Fresh generation must not turn unknown space or renamed IDs into evidence."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from selection.budget import admit
from selection.regenerate_candidate_inputs import (
    add_metadata_reserve, candidate_inventory, merge_source_degrees, pool_comparison, source_job)
from selection.select import digest


def candidate(identifier='old', definition='definition'):
    return dict(id=identifier, definition_key=definition, kind=1, keys=['p'],
        nodes=[dict(binding='p', labels=['P'])], columns=[], predicates=[],
        source_query='MATCH (p:P) RETURN p AS key_0', storage=dict(kind='vertex'))


class FreshCandidateGenerationTests(unittest.TestCase):
    def degree_fixture(self):
        pair = dict(source_vertex='P', destination_vertex='Q')
        vertices = [dict(type_id=0, type_name='P', count=2), dict(type_id=1, type_name='Q', count=3)]
        edge = dict(type_id=0, type_name='R', vertex_type_pair_statistics=[dict(pair, count=4)])
        base = dict(vertex_type_statistics=vertices, edge_type_statistics=[edge], total_edge_count=4)
        schema = dict(schema=dict(vertex_types=[dict(type_id=i, type_name=name) for i,name in enumerate(('P','Q'))],
            edge_types=[dict(type_id=0, type_name='R', vertex_type_pair_relations=[pair])]))
        first, second = [dict(pair, relationship='R', direction=direction,
            vertex_count=count, edge_count=4) for direction,count in [('OUT',2),('IN',3)]]
        supplied = copy.deepcopy(base)
        supplied['degree_statistics'] = dict(complete=True, endpoints=[first, second], pairs=[])
        supplied['degree_statistics_provenance'] = dict(query_latencies_used=False)
        supplied['edge_type_statistics'].append(dict(type_id=1, type_name='old_virtual_index',
            vertex_type_pair_statistics=[dict(pair,count=99)]))
        supplied['total_edge_count'] = 103
        return base, schema, supplied

    def test_degree_import_keeps_only_original_types_and_totals(self):
        base,schema,supplied = self.degree_fixture()
        merged = merge_source_degrees(base,schema,supplied)
        self.assertEqual(merged['edge_type_statistics'],base['edge_type_statistics'])
        self.assertEqual(merged['total_edge_count'],4)
        self.assertEqual(merged['degree_statistics'],supplied['degree_statistics'])
        self.assertNotIn('degree_statistics',base)

    def test_degree_import_refuses_stale_counts_or_virtual_endpoints(self):
        for defect in ('base_count','endpoint_type','endpoint_count','omitted_endpoint','foreign_pair'):
            base,schema,supplied = self.degree_fixture()
            if defect=='base_count':
                supplied['vertex_type_statistics'][0]['count']=1
            elif defect=='endpoint_type':
                supplied['degree_statistics']['endpoints'][0]['relationship']='old_virtual_index'
            elif defect=='endpoint_count':
                supplied['degree_statistics']['endpoints'][0]['edge_count']=3
            elif defect=='omitted_endpoint':
                supplied['degree_statistics']['endpoints'].pop()
            else:
                supplied['degree_statistics']['pairs']=[dict(first=supplied['degree_statistics']['endpoints'][0],
                    second=supplied['degree_statistics']['endpoints'][1])]
            with self.subTest(defect=defect),self.assertRaises(ValueError):
                merge_source_degrees(base,schema,supplied)

    def test_reserve_changes_budget_admission_without_reviving_unknown_space(self):
        known, unknown = candidate(), candidate('unknown', 'unknown-definition')
        estimates = {'old': dict(status='estimated', estimated_bytes=10,
            definition_key=known['definition_key'], source_query_sha256=digest(known['source_query']),
            physical_estimate=dict(estimated_bytes=10)),
            'unknown': dict(status='unknown', estimated_bytes=None, reason='unbound source cardinality',
                definition_key=unknown['definition_key'], source_query_sha256=digest(unknown['source_query']))}
        enumeration = dict(candidates=[known, unknown], uses=[], input={})
        adjusted = add_metadata_reserve(estimates, 20)
        self.assertEqual(estimates['old']['estimated_bytes'], 10)
        self.assertEqual(adjusted['unknown'], estimates['unknown'])
        self.assertEqual(adjusted['old']['physical_estimate']['estimated_bytes'], 30)
        accepted, audit = admit(enumeration, adjusted, 29)
        self.assertEqual(accepted['candidates'], [])
        self.assertEqual(audit['decisions']['old']['status'], 'budget_exceeded_estimate')
        self.assertEqual(audit['decisions']['unknown']['status'], 'budget_unknown')
        accepted, _ = admit(enumeration, adjusted, 30)
        self.assertEqual([row['id'] for row in accepted['candidates']], ['old'])

    def test_reserve_refuses_inconsistent_or_already_adjusted_storage(self):
        estimates = {'old': dict(status='estimated', estimated_bytes=10,
                                physical_estimate=dict(estimated_bytes=11))}
        with self.assertRaisesRegex(ValueError, 'disagree'):
            add_metadata_reserve(estimates, 20)
        estimates['old']['physical_estimate']['estimated_bytes'] = 10
        with self.assertRaisesRegex(ValueError, 'exactly once'):
            add_metadata_reserve(add_metadata_reserve(estimates, 20), 20)

    def test_identity_comparison_records_merges_and_new_three_read_plans(self):
        old_candidates = [candidate('old-a', 'old-key-a'), candidate('old-b', 'old-key-b')]
        new_candidates = [candidate('new', 'canonical-key')]
        old = dict(candidates=old_candidates, uses=[dict(reads=[{}], candidate_ids=['old-a'])])
        new = dict(candidates=new_candidates, uses=[dict(reads=[{}, {}, {}], candidate_ids=['new'] * 3)])
        prepared = dict(pending_plans=[dict(query_id='q')], jobs=[dict(id='job')],
                        queries={'q': dict(generation_complete=True, truncated=False)})
        after = copy.deepcopy(prepared)
        after['pending_plans'].append(dict(query_id='q'))
        report = pool_comparison(old, new, prepared, after)
        self.assertEqual(report['exact_source_layout_merge_count'], 1)
        self.assertEqual(report['retained_exact_definition_count'], 0)
        self.assertEqual(report['current_usage_arities'],
                         [dict(read_count=3, distinct_index_count=1, count=1)])
        self.assertEqual(report['current_plans']['plan_count'], 2)
        self.assertFalse(report['prior_candidate_observations_used'])
        self.assertEqual(report['status'], 'differences_recorded_not_required_to_be_equal')

    def test_layout_identity_does_not_match_different_semantics(self):
        original = candidate()
        for key, value in [('source_query', 'MATCH (p:P) WHERE p.id = 1 RETURN p AS key_0'),
                           ('storage', dict(kind='derived_edge')), ('keys', []),
                           ('columns', [dict(kind=1, type='INT64')])]:
            changed = dict(original, **{key: value})
            before = candidate_inventory(dict(candidates=[original]))[0]
            after = candidate_inventory(dict(candidates=[changed]))[0]
            self.assertNotEqual(before['exact_source_layout_sha256'], after['exact_source_layout_sha256'])

    def test_embedded_job_fallback_retains_frequency_limits_and_constraints(self):
        job = dict(schema='/old/schema.yaml', queries=[dict(id='q', cypher='RETURN 1',
            executions=[dict(count=17, parameters={})])], limits=dict(views=3),
            constraints=dict(relationship=[dict(single_valued=True)]), scope='proper_subpaths')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'enumeration').mkdir()
            (root / 'enumeration/result.json').write_text(json.dumps(dict(input=job)))
            self.assertEqual(source_job(root), job)
            (root / 'prepare').mkdir()
            current = dict(job, schema='/current/schema.yaml')
            (root / 'prepare/job.json').write_text(json.dumps(current))
            self.assertEqual(source_job(root), current)


if __name__ == '__main__':
    unittest.main()
