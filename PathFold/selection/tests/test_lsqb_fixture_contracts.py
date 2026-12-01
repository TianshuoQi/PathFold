"""Synthetic bag tests must respect each rewrite's actual assumptions."""
import unittest

from selection.lsqb_selected_complex_fixtures import (
    EDGE_TYPES, contract_graph, contract_violations, overlapping_typed_ids, oracle, read, DEFAULT_ORACLE)


class LSQBFixtureContractTests(unittest.TestCase):
    def test_cross_type_id_collisions_preserve_the_typed_graph(self):
        fixture = read(DEFAULT_ORACLE)
        nodes,edges = overlapping_typed_ids(fixture['nodes'],fixture['edge_bags'])
        self.assertTrue(set(nodes['Post']) & set(nodes['Comment']))
        self.assertEqual(oracle(nodes,edges),oracle(fixture['nodes'],fixture['edge_bags']))
        self.assertEqual({name:len(rows) for name,rows in edges.items()},
                         {name:len(rows) for name,rows in fixture['edge_bags'].items()})

    def test_at_most_one_counts_parallel_occurrences_not_distinct_destinations(self):
        edges = {name:[] for name,_,_ in EDGE_TYPES}
        edges['Comment_replyOf_Post']=[[1,10],[1,10]]
        contract = dict(types=['Comment_replyOf_Post'],at_most_one_outgoing=True)
        failures = contract_violations(edges,[contract])
        self.assertEqual(failures[0]['violations'][0]['rows'],2)
        fixed,removed = contract_graph(edges,[contract])
        self.assertEqual(fixed['Comment_replyOf_Post'],[[1,10]])
        self.assertEqual(len(removed),1)

    def test_union_functionality_is_stronger_than_separate_type_functionality(self):
        edges = {name:[] for name,_,_ in EDGE_TYPES}
        edges['Comment_replyOf_Post']=[[1,10]]
        edges['Comment_replyOf_Comment']=[[1,20]]
        separate = [dict(types=[name],at_most_one_outgoing=True)
                    for name in ('Comment_replyOf_Post','Comment_replyOf_Comment')]
        union = [dict(types=['Comment_replyOf_Post','Comment_replyOf_Comment'],at_most_one_outgoing=True)]
        self.assertFalse(contract_violations(edges,separate))
        self.assertTrue(contract_violations(edges,union))

    def test_declared_fixture_keeps_unrestricted_bags_and_oracle_changes(self):
        fixture = read(DEFAULT_ORACLE)
        edges = fixture['edge_bags']
        contracts = [dict(types=[name],unique_endpoints=True,at_most_one_outgoing=True)
            for name in ('Post_hasCreator_Person','Comment_hasCreator_Person',
                         'Comment_replyOf_Post','Comment_replyOf_Comment')]
        fixed,removed = contract_graph(edges,contracts)
        self.assertFalse(contract_violations(fixed,contracts))
        self.assertTrue(removed)
        self.assertEqual(fixed['Person_knows_Person'],edges['Person_knows_Person'])
        self.assertEqual(fixed['Person_likes_Post'],edges['Person_likes_Post'])
        self.assertNotEqual(oracle(fixture['nodes'],fixed)['q4'],oracle(fixture['nodes'],edges)['q4'])
        self.assertEqual(oracle(fixture['nodes'],fixed)['q6'],oracle(fixture['nodes'],edges)['q6'])


if __name__=='__main__':
    unittest.main()
