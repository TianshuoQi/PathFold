"""Earlier true endpoint predicates can prove a complete filtered count."""
import unittest

from tests.unittest import test_complete_filtered_group_rewrite as groups


BASE = "MATCH(t:Tag),(p:Person) WHERE t.name='chosen' "
PATTERN = groups.PATTERN.replace(" AND t.name='chosen'", '')
TAIL = 'RETURN t.id AS tag,p.id AS person,count(DISTINCT m) AS n ORDER BY tag,person'
SCORE = (BASE + 'OPTIONAL MATCH(p)-[i:I]->(t) '
         'WITH t,p,count(DISTINCT i) AS previous WITH t,p,100*previous AS score ')
NULLABLE = ("MATCH(t:Tag) WHERE t.name='chosen' "
            'OPTIONAL MATCH(p:Person)-[:I]->(t) WITH t,p OPTIONAL MATCH ' + PATTERN + TAIL)


def rejected_queries():
    return {
        'optional-fact': 'MATCH(t:Tag),(p:Person) OPTIONAL MATCH(p)-[i:I]->(t) '
            "WHERE t.name='chosen' WITH t,p,count(DISTINCT i) AS previous "
            'OPTIONAL MATCH ' + PATTERN + TAIL,
        'disjunction': "MATCH(t:Tag),(p:Person) WHERE t.name='chosen' OR t.name='other' "
            'WITH t,p OPTIONAL MATCH ' + PATTERN + TAIL,
        'different-endpoint': "MATCH(chosen:Tag) WHERE chosen.name='chosen' "
            'WITH chosen MATCH(t:Tag),(p:Person) WITH t,p OPTIONAL MATCH ' + PATTERN + TAIL,
        'rebound-alias': "MATCH(t:Tag) WHERE t.name='chosen' WITH t "
            'MATCH(other:Tag),(p:Person) WITH other AS t,p OPTIONAL MATCH ' + PATTERN + TAIL,
        'future-filter': 'MATCH(t:Tag),(p:Person) OPTIONAL MATCH ' + PATTERN +
            "WITH t,p,count(DISTINCT m) AS n WHERE t.name='chosen' RETURN t.id,p.id,n",
        'hidden-filter': SCORE + 'OPTIONAL MATCH ' + PATTERN + 'AND m.id>10 ' + TAIL,
        'missing-group-key': SCORE + 'OPTIONAL MATCH ' + PATTERN +
            'RETURN p.id,count(DISTINCT m) AS n',
        'unproved-reading-scope': BASE + 'WITH t,p UNWIND [1,2] AS token WITH t,p '
            'OPTIONAL MATCH ' + PATTERN + TAIL,
    }


@unittest.skipUnless(groups.PROBE.is_file(), 'build check_index_rewrites first')
class CarriedMatchPredicateMetadata(unittest.TestCase):
    check = groups.CompleteFilteredGroupMetadata.check

    def test_mandatory_condition_supplies_same_part_and_carried_count_source(self):
        queries = {
            'same-part': BASE + 'OPTIONAL MATCH ' + PATTERN + TAIL,
            'with': BASE + 'WITH t,p OPTIONAL MATCH ' + PATTERN + TAIL,
            'aggregate-with': SCORE + 'OPTIONAL MATCH ' + PATTERN + groups.TAIL,
            'mandatory': SCORE + 'MATCH ' + PATTERN + groups.TAIL,
            'nullable-other-endpoint': NULLABLE,
        }
        for row in self.check(queries):
            self.assertTrue(row['automatic_rewrite_success'], row)
            self.assertIn('v', {r.get('property') for r in row['introduced_reads']})

    def test_direct_alias_distinct_and_prior_with_filter_preserve_identity(self):
        queries = {
            'alias': BASE + 'WITH t AS picked,p WITH picked AS t,p OPTIONAL MATCH ' + PATTERN + TAIL,
            'distinct': BASE + 'WITH DISTINCT t,p OPTIONAL MATCH ' + PATTERN + TAIL,
            'with-filter': "MATCH(t:Tag),(p:Person) WITH t,p WHERE t.name='chosen' "
                'OPTIONAL MATCH ' + PATTERN + TAIL,
        }
        for row in self.check(queries):
            self.assertTrue(row['automatic_rewrite_success'], row)

    def test_optional_future_disjunctive_or_rebound_facts_do_not_supply_source(self):
        for row in self.check(rejected_queries()):
            self.assertFalse(row['automatic_rewrite_success'], row)

    def test_scalar_key_projection_does_not_preserve_node_fact(self):
        queries = {
            'scalar-key': BASE + 'WITH t.id AS key,p MATCH(t:Tag) WHERE t.id=key '
                'OPTIONAL MATCH ' + PATTERN + TAIL,
        }
        for row in self.check(queries):
            self.assertFalse(row['automatic_rewrite_success'], row)


@unittest.skipUnless(groups.RUNNER.is_file(), 'build index_rewrite_fixture_runner first')
class CarriedMatchPredicateExecution(unittest.TestCase):
    execute = groups.CompleteFilteredGroupExecution.execute

    def compare(self, queries):
        baseline = self.execute(groups.graph(), queries, False)
        actual = self.execute(groups.graph() + [
            'CREATE REL TABLE Pair(FROM Tag TO Person,v INT64)',
        ] + groups.candidate()['fills'], queries, True)
        self.assertEqual(actual, baseline)
        return actual

    def test_filtered_counts_preserve_parallel_rows_typed_ids_and_missing_groups(self):
        queries = {
            'optional': SCORE + 'OPTIONAL MATCH ' + PATTERN + groups.TAIL,
            'mandatory': SCORE + 'MATCH ' + PATTERN + groups.TAIL,
            'duplicate-outer': "MATCH(o:Outer),(t:Tag),(p:Person) WHERE t.name='chosen' "
                'WITH o,t,p OPTIONAL MATCH ' + PATTERN + TAIL,
            'empty': (SCORE + 'OPTIONAL MATCH ' + PATTERN + groups.TAIL)
                .replace("t.name='chosen'", "t.name='absent'"),
        }
        result = self.compare(queries)
        self.assertEqual(result['optional']['rows'],
            [[1, 1, 200, 2], [1, 2, 100, 1], [1, 3, 0, 0],
             [3, 1, 0, 0], [3, 2, 0, 0], [3, 3, 0, 0]])
        self.assertEqual(result['mandatory']['rows'], [[1, 1, 200, 2], [1, 2, 100, 1]])
        self.assertEqual(result['duplicate-outer']['rows'],
            [[1, 1, 2], [1, 2, 1], [1, 3, 0], [3, 1, 0], [3, 2, 0], [3, 3, 0]])
        self.assertEqual(result['empty']['rows'], [])

    def test_unproved_conditions_keep_unfiltered_and_zero_count_groups(self):
        queries = rejected_queries()
        # A later WHERE intentionally filters groups after their aggregate;
        # the earlier source eligibility proof must still reject that input.
        result = self.compare(queries)
        for name in ['optional-fact', 'disjunction', 'different-endpoint', 'rebound-alias']:
            self.assertIn([2, 1, 1], result[name]['rows'], name)
            self.assertIn([3, 3, 0], result[name]['rows'], name)

    def test_known_tag_filter_does_not_make_an_optional_person_non_null(self):
        result = self.compare({'nullable': NULLABLE})
        self.assertEqual(result['nullable']['rows'], [[1, 1, 2], [1, 2, 1], [3, None, 0]])


if __name__ == '__main__':
    unittest.main()
