"""A safe SET value source equals the old manual FILL only conditionally."""
from pathlib import Path
import unittest

import yaml

from myscripts.audit_manual_candidate_coverage import Schema, Unsupported, canonical, parse_source


ROOT = next(parent for parent in Path(__file__).resolve().parents
            if (parent / 'myscripts/rewrite_index_query.py').exists())
DATA = yaml.safe_load((ROOT / 'tests/resources/ldbc/configs/graph-bi.yaml').read_text())
PREFIX = 'MATCH(a:PERSON)-[:KNOWS]->(b:PERSON) '
TAIL = 'OPTIONAL MATCH(a)<-[:HASCREATOR]-(m:POST) WITH a,b,COUNT(m) AS n RETURN a,b,n'
UNIQUE = {'relationships': [{'types': ['KNOWS'], 'unique_endpoints': True}]}


class DistinctSeedCoverageTests(unittest.TestCase):
    def test_only_proved_unique_initial_pair_seed_can_be_erased(self):
        schema = Schema(DATA, UNIQUE)
        old = canonical(parse_source(PREFIX + TAIL, 2, schema), schema)
        new = canonical(parse_source(PREFIX + 'WITH DISTINCT a,b ' + TAIL, 2, schema), schema)
        self.assertEqual(old['graph'], new['graph'])
        self.assertEqual(old['values'], new['values'])
        self.assertIn('initial_endpoint_distinct_is_redundant_under_unique_relationship_endpoints:KNOWS', new['conditions'])

    def test_parallel_or_unproved_carriers_remain_a_real_manual_difference(self):
        for proof in ({}, {'relationships': [{'types': ['LIKES'], 'unique_endpoints': True}]},
                      {'relationships': [{'types': ['KNOWS'], 'at_most_one_outgoing': False}]}):
            with self.subTest(proof=proof), self.assertRaises(Unsupported):
                parse_source(PREFIX + 'WITH DISTINCT a,b ' + TAIL, 2, Schema(DATA, proof))

    def test_witness_dedup_extra_initial_patterns_and_projected_values_rejected(self):
        queries = [PREFIX + 'WITH a,b WITH DISTINCT a,b ' + TAIL,
                   PREFIX + 'OPTIONAL MATCH(a)<-[:HASCREATOR]-(m:POST) WITH DISTINCT a,b,m RETURN a,b,COUNT(m)',
                   PREFIX + 'MATCH(c:PERSON) WITH DISTINCT a,b ' + TAIL,
                   PREFIX + 'WITH DISTINCT a,b,a.id AS id ' + TAIL,
                   PREFIX + 'WITH DISTINCT a ' + TAIL]
        for query in queries:
            with self.subTest(query=query), self.assertRaises(Unsupported):
                parse_source(query, 2, Schema(DATA, UNIQUE))


if __name__ == '__main__':
    unittest.main()
