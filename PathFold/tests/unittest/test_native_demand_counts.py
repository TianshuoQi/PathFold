"""Pure Python checks for full-body summaries of parallel demand carriers."""
import copy
import importlib
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from myscripts.index_candidate_domain_reads import enrich_domain_reads
from myscripts.index_candidate_domains import enrich_demand_domains
from myscripts.index_native_materialization import native_realizations, physical_realization, physical_source_enumeration
from myscripts.rewrite_index_query import render_query
from tests.unittest.test_index_candidate_domain_reads import fixture as domain_fixture, QUERY


PRIMARY = {label: 'id' for label in ('PERSON', 'COMMENT', 'POST')}


def fixture(*, label_counts=False, trailing_domain=False, undirected_body=False):
    original = domain_fixture()
    body = ('MATCH (n0:PERSON)-[e0:LIKES]->(n1:COMMENT:POST), '
            '(n1:COMMENT:POST)-[e1:CREATOR]->(n2:PERSON)')
    if undirected_body:
        body = body.replace('[e0:LIKES]->', '[e0:LIKES]-')
        original['query_parts']['example/0/2']['relationships'][0]['directed'] = False
    original['candidates'][0]['source_query'] = body + ' RETURN n0 AS key_0,n2 AS key_1,COUNT(*) AS value_0'
    original['input']['limits']['columns'] = 2 if label_counts else 1
    original['input']['queries'] = [dict(id='example', cypher=QUERY)]
    enriched = enrich_domain_reads(enrich_demand_domains(original))
    enriched['candidates'] = [c for c in enriched['candidates'] if c.get('derivation') and
                              len(c['columns']) == (2 if label_counts else 1)]
    ids = {c['id'] for c in enriched['candidates']}
    enriched['uses'] = [u for u in enriched['uses'] if set(u['candidate_ids']) <= ids]
    for candidate in enriched['candidates']:
        candidate['validation']['source_binding'] = 'passed'
    if trailing_domain:
        candidate = enriched['candidates'][0]
        use = next(use for use in enriched['uses'] if use['candidate_ids'] == [candidate['id']])
        keys = candidate['keys']
        candidate['source_query'] = (body + ' MATCH (' + keys[0] + ')-[:KNOWS]->(' + keys[1] + ') RETURN ' +
            ','.join(key + ' AS key_' + str(i) for i, key in enumerate(keys)) + ',COUNT(*) AS value_0')
        candidate.pop('derivation')
        use.pop('demand_domain_read')
        enriched['candidates'], enriched['uses'] = [candidate], [use]
    return enriched


def render(enumeration, use, accesses):
    use = dict(use, query_part=enumeration['query_parts']['example/0/2'])
    return render_query(QUERY, [use], accesses, {c['id']: c for c in enumeration['candidates']})


class NativeDemandCountTests(unittest.TestCase):
    def test_body_is_grouped_without_multiplying_demand_edges(self):
        for trailing in (False, True):
            with self.subTest(trailing=trailing):
                original = fixture(trailing_domain=trailing)
                before = copy.deepcopy(original)
                native, accesses, builds, rejected = native_realizations(original, PRIMARY)
                self.assertEqual(original, before)
                self.assertFalse(rejected)
                self.assertEqual(len(native['candidates']), len(original['candidates']))
                for candidate in native['candidates']:
                    proof = candidate['native_physical_realization']
                    self.assertEqual(candidate['storage']['kind'], 'derived_edge')
                    self.assertTrue(candidate['storage']['unique_key'])
                    self.assertTrue(candidate['storage']['covers_all_keys'])
                    self.assertNotIn('KNOWS', candidate['source_query'])
                    self.assertIn('COUNT(*)', candidate['source_query'])
                    self.assertNotIn('WITH', candidate['source_query'])
                    self.assertEqual(proof['source_cardinality'], 'requires_physical_source_estimate')
                    self.assertTrue(proof['does_not_assume_unique_endpoints'])
                    self.assertTrue(all('KNOWS' not in branch['fill'] for branch in builds[candidate['id']]['branches']))
                    self.assertEqual(accesses[candidate['id']]['native_kind'], 'derived_edge')

    def test_direction_pair_expands_to_two_independent_reads_with_provenance(self):
        original = fixture()
        self.assertEqual(len(original['uses']), 3)
        native, accesses, _, rejected = native_realizations(original, PRIMARY)
        self.assertFalse(rejected)
        self.assertEqual(len(native['uses']), 4)
        self.assertEqual(native['native_usage_lowering'], dict(original_uses=3, physical_uses=4,
            additional_independent_alternatives=1, failed_original_uses=0, original_candidates_preserved=True))
        represented = set()
        paired = []
        for use in native['uses']:
            proof = use['native_demand_count_summary']
            represented.add(proof['original_usage_index'])
            self.assertEqual(len(use['candidate_ids']), 1)
            self.assertEqual(len(use['reads']), 1)
            self.assertEqual(use['recoveries'][0]['reads'], [0])
            self.assertNotIn('demand_domain_read', use)
            result = render(native, use, accesses)
            self.assertEqual(result['status'], 'rewritten', result)
            self.assertEqual(result['requires'], use['candidate_ids'])
            if len(proof['enumerated_candidate_ids']) == 2:
                paired.append(use['candidate_ids'][0])
        self.assertEqual(represented, {0, 1, 2})
        self.assertEqual(set(paired), {c['id'] for c in native['candidates']})

    def test_parallel_and_zero_demand_rows_keep_original_match_and_sum(self):
        native, accesses, _, _ = native_realizations(fixture(), PRIMARY)
        for use in native['uses']:
            self.assertFalse(use['grouping_context']['constraints'])
            result = render(native, use, accesses)
            self.assertEqual(result['status'], 'rewritten', result)
            query = result['cypher']
            self.assertEqual(query.count(':KNOWS'), 1)
            self.assertIn('OPTIONAL MATCH', query)
            self.assertIn('SUM(', query)
            self.assertIn('IS NULL THEN 0', query)
            self.assertNotIn('START_NODE(', query)
            self.assertNotIn('END_NODE(', query)

    def test_label_partition_values_stay_in_full_body_source(self):
        native, _, _, rejected = native_realizations(fixture(label_counts=True), PRIMARY)
        self.assertFalse(rejected)
        for candidate in native['candidates']:
            self.assertEqual(len(candidate['columns']), 2)
            self.assertIn("SUM(CASE WHEN label(`n1`) = 'POST' THEN 1 ELSE 0 END)", candidate['source_query'])
            self.assertNotIn('KNOWS', candidate['source_query'])

    def test_undirected_body_allows_reversed_storage_of_the_same_bound_edge(self):
        original = fixture(undirected_body=True)
        for use in original['uses']:
            rel = use['query_part']['relationships'][0]
            rel['source'], rel['destination'] = rel['destination'], rel['source']
        native, _, _, rejected = native_realizations(original, PRIMARY)
        self.assertFalse(rejected)
        self.assertTrue(all('native_lowering_error' not in use for use in native['uses']))

    def test_bad_usage_is_retained_and_does_not_render(self):
        for change in ('distinct', 'domain', 'partial', 'group', 'second-region', 'wrong-aggregate'):
            with self.subTest(change=change):
                original = fixture()
                use = copy.deepcopy(next(u for u in original['uses'] if len(u['reads']) == 2))
                original['uses'] = [use]
                if change == 'distinct':
                    use['recoveries'][0]['aggregate']['distinct'] = True
                elif change == 'domain':
                    use['query_part']['nodes'][2]['labels'] = ['POST']
                elif change == 'partial':
                    use['reads'][0]['covered_relationships'].pop()
                elif change == 'group':
                    use['group_by'].append(copy.deepcopy(use['recoveries'][0]['aggregate']['children'][0]))
                elif change == 'second-region':
                    use['reads'][1]['covered_relationships'] = [0, 1]
                else:
                    use['query_part']['aggregates'][0]['cypher'] = 'SUM(1)'
                native, accesses, _, _ = native_realizations(original, PRIMARY)
                self.assertEqual(len(native['uses']), 1)
                self.assertEqual(len(native['uses'][0]['candidate_ids']), 2)
                self.assertIn('native_lowering_error', native['uses'][0])
                self.assertEqual(render(native, native['uses'][0], accesses)['status'], 'unsupported')

    def test_unproved_source_shapes_do_not_change_representation(self):
        for change in ('distinct-count', 'predicate', 'body-demand', 'wrong-domain', 'wrong-key', 'sum-value'):
            with self.subTest(change=change):
                candidate = fixture(label_counts=True)['candidates'][0]
                if change == 'distinct-count':
                    candidate['source_query'] = candidate['source_query'].replace('COUNT(*)', 'COUNT(DISTINCT n1)')
                elif change == 'predicate':
                    candidate['source_query'] = candidate['source_query'].replace('RETURN ', 'WHERE n1.id > 0 RETURN ')
                elif change == 'body-demand':
                    candidate['source_query'] = candidate['source_query'].replace(':LIKES', ':KNOWS')
                elif change == 'wrong-domain':
                    candidate['source_query'] = candidate['source_query'].replace(':`KNOWS`', ':`OTHER`')
                elif change == 'wrong-key':
                    candidate['keys'].reverse()
                else:
                    candidate['columns'][1]['expression']['cypher'] = 'n1.id'
                physical, proof = physical_realization(candidate)
                self.assertIsNone(proof)
                self.assertEqual(physical, candidate)

    def test_pricing_and_direct_script_import_use_the_identical_new_source(self):
        original = fixture()
        physical = physical_source_enumeration(original)
        native, _, _, _ = native_realizations(original, PRIMARY)
        for planned, actual in zip(physical['candidates'], native['candidates']):
            self.assertEqual(planned['source_query'], actual['source_query'])
            self.assertEqual(planned['physical_definition_key'], actual['physical_definition_key'])
        with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[2] / 'myscripts'), *sys.path]):
            direct = importlib.import_module('index_native_materialization')
            self.assertEqual(direct.physical_realization(original['candidates'][0]),
                             physical_realization(original['candidates'][0]))


if __name__ == '__main__':
    unittest.main()
