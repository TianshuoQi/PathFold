import copy
import unittest
from types import SimpleNamespace

from myscripts.index_stage_statistics import (distinct_boundaries, cardinality_query,
    stage_boundaries, stage_profile, matching_stage_profiles, parameter_fingerprint)


class StageStatisticsTests(unittest.TestCase):
    def test_quoted_aliases_have_same_signature(self):
        original = 'MATCH(p:P) WITH DISTINCT p,p.x AS x MATCH(q:Q) RETURN p,q'
        rewrite = 'MATCH (`p`:`P`) WITH DISTINCT `p`, `p`.`x` AS `x` MATCH(q:Q) RETURN p,q'
        a, = distinct_boundaries(original)
        b, = distinct_boundaries(rewrite)
        self.assertEqual(a['signature'], b['signature'])
        self.assertEqual(a['keys'], ['p', 'x'])
        self.assertIn('count(DISTINCT `x`) + CASE WHEN count(*) > count(`x`) THEN 1 ELSE 0 END AS ndv_1', cardinality_query(a))

    def test_nullable_group_domain_counts_null_once(self):
        query = 'MATCH(p:P) OPTIONAL MATCH(p)-[:R]->(q:Q) WITH DISTINCT q.x AS x MATCH(r:R) RETURN x,r'
        boundary, = stage_boundaries(query)
        self.assertIn('count(DISTINCT `x`) + CASE WHEN count(*) > count(`x`) THEN 1 ELSE 0 END',
                      cardinality_query(boundary))
        stats = self.scoped_statistics(query)
        profile, = stats.selection_statistics['query_stage_cardinalities']['q']
        self.assertEqual(profile['identity']['ndv_semantics'], 'distinct_values_including_null')
        profile['identity'].pop('ndv_semantics')
        self.assertEqual(matching_stage_profiles(query, stats)[0], [])

    def test_ambiguous_repeated_projection_is_excluded(self):
        query = 'MATCH(p:P) WITH DISTINCT p MATCH(p)-[:R]->(q) WITH DISTINCT p MATCH(p)-[:S]->(r) RETURN r'
        self.assertEqual(distinct_boundaries(query), [])

    def test_post_projection_filter_or_limit_is_not_transferred(self):
        for tail in ('WHERE p.x>1 MATCH(q:Q)', 'ORDER BY p.x LIMIT 4 MATCH(q:Q)'):
            self.assertEqual(distinct_boundaries('MATCH(p:P) WITH DISTINCT p ' + tail + ' RETURN p,q'), [])

    def test_opaque_projection_is_excluded(self):
        self.assertEqual(distinct_boundaries('MATCH(p:P) WITH DISTINCT p.x+1 AS a MATCH(q:Q) RETURN a,q'), [])

    def scoped_statistics(self, query, parameters=None):
        boundary, = stage_boundaries(query)
        profile = stage_profile(boundary, rows=4, ndv={key: 4 for key in boundary['keys']},
            dataset_fingerprint='snapshot-a', query_id='q', parameters=parameters or {})
        stats = SimpleNamespace(query_id='q', parameter_values=parameters or {},
            selection_statistics={'dataset_fingerprint': 'snapshot-a',
                'query_stage_cardinalities': {'q': [profile]}})
        return stats

    def test_parameter_values_and_types_are_part_of_identity(self):
        query = 'MATCH(p:P) WHERE p.x=$x WITH DISTINCT p MATCH(q:Q) RETURN p,q'
        stats = self.scoped_statistics(query, {'x': 1})
        self.assertEqual(len(matching_stage_profiles(query, stats)[0]), 1)
        for value in (2, '1', True, None):
            stats.parameter_values = {'x': value}
            self.assertEqual(matching_stage_profiles(query, stats)[0], [])
        self.assertNotEqual(parameter_fingerprint({'x': 1}, {'x': 'INT64'}),
                            parameter_fingerprint({'x': 1}, {'x': 'TIMESTAMP'}))

    def test_matching_aliases_do_not_prove_matching_inputs(self):
        original = 'MATCH(p:P)-[:R]->(q:Q) WHERE q.x>1 WITH DISTINCT p MATCH(r:R) RETURN p,r'
        stats = self.scoped_statistics(original)
        for query in (original.replace('q.x>1', 'q.x>2'),
                      original.replace('-[:R]->', '<-[:R]-'),
                      original.replace('MATCH(p:P)', 'OPTIONAL MATCH(p:P)')):
            self.assertEqual(matching_stage_profiles(query, stats)[0], [])
        stats.selection_statistics['dataset_fingerprint'] = 'snapshot-b'
        self.assertEqual(matching_stage_profiles(original, stats)[0], [])

    def test_identical_prefix_can_be_shared_with_a_different_suffix(self):
        query = 'MATCH(p:P) WITH DISTINCT p MATCH(q:Q) RETURN p,q'
        stats = self.scoped_statistics(query)
        rewrite = 'MATCH (`p`:`P`) WITH DISTINCT `p` MATCH(r:R) RETURN p,r'
        self.assertEqual(len(matching_stage_profiles(rewrite, stats)[0]), 1)

    def test_legacy_incomplete_or_conflicting_profiles_are_not_exact(self):
        query = 'MATCH(p:P) WITH DISTINCT p MATCH(q:Q) RETURN p,q'
        stats = self.scoped_statistics(query)
        records = stats.selection_statistics['query_stage_cardinalities']['q']
        duplicate = copy.deepcopy(records[0])
        duplicate['rows'] = 8
        records.append(duplicate)
        self.assertEqual(matching_stage_profiles(query, stats), ([], ['conflicting_stage_counts']))
        records.pop()
        records[0]['collection']['complete'] = False
        self.assertEqual(matching_stage_profiles(query, stats)[0], [])
        records[0].pop('profile_version')
        self.assertEqual(matching_stage_profiles(query, stats)[0], [])

    def test_group_boundary_is_before_top_n_and_uses_joint_domain(self):
        query = ('MATCH(p:P)-[:R]->(q:Q) WITH p,q.x AS x,count(*) AS n '
                 'ORDER BY n DESC LIMIT 3 RETURN p,x,n')
        boundary, = stage_boundaries(query)
        self.assertEqual(boundary['operator'], 'AGGREGATE')
        self.assertEqual(boundary['keys'], ['p', 'x'])
        self.assertEqual(boundary['logical_keys'], ['p', 'q.x'])
        self.assertNotIn('LIMIT', cardinality_query(boundary))
        self.assertIn('count(DISTINCT `x`)', cardinality_query(boundary))
        self.assertEqual(len(matching_stage_profiles(query, self.scoped_statistics(query))[0]), 1)

    def test_mixed_scalar_aggregate_is_not_a_simple_boundary(self):
        query = 'MATCH(p:P) WITH sum(p.x)+min(p.y) AS total RETURN total'
        self.assertEqual(stage_boundaries(query), [])

    def test_invalid_counts_are_rejected_including_boolean_and_excess_ndv(self):
        boundary, = stage_boundaries('MATCH(p:P) WITH DISTINCT p MATCH(q:Q) RETURN p,q')
        for rows, ndv in ((True, {'p': 1}), (1, {'p': 2}), (-1, {'p': 0}), (1, {})):
            with self.assertRaises(ValueError):
                stage_profile(boundary, rows=rows, ndv=ndv, dataset_fingerprint='s', query_id='q', parameters={})

    def test_projection_mapping_cannot_override_the_scoped_group_keys(self):
        query = 'MATCH(p:P) WITH p.x AS x,count(*) AS n RETURN x,n'
        stats = self.scoped_statistics(query)
        stats.selection_statistics['query_stage_cardinalities']['q'][0]['logical_keys'] = ['p.y']
        self.assertEqual(matching_stage_profiles(query, stats), ([], ['invalid_stage_count']))


if __name__ == '__main__':
    unittest.main()
