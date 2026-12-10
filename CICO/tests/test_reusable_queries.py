"""Regression checks for parameter reuse and the two-hop count substitution."""

import datetime
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT)]

import kuzu_optimized_coverage as coverage  # noqa: E402
import workloads as W  # noqa: E402
from cico.reusable_parameters import restore_node_key  # noqa: E402
from cico.statements import classify, split_script  # noqa: E402
from cico.two_hop_counts import rewrite as rewrite_two_hop_count  # noqa: E402

try:
    import kuzu
except ImportError:
    kuzu = None


CASES = (
    ('neo4j', 'ldbc-bi', 'bi-17', 'delta', 'ROOT_FORUM()'),
    ('neo4j', 'finbench', 'tcr-11', 'id', 'Person(tcr11LoanAmount,tcr11LoanCount)'),
    ('neo4j', 'tpch', 'q18', 'quantity', 'Orders(tpchQtySum)'),
    ('kuzu', 'finbench', 'tcr-10', 'id2', 'Person(tcr10InvestCompanyCount)'),
    ('kuzu', 'finbench', 'tcr-11', 'id', 'Person(tcr11LoanAmount,tcr11LoanCount)'),
    ('kuzu', 'lsqb', 'q6', None, 'Person(lsqb_q6_neighbor_interest_count)'),
)


def result_for(system, workload, name):
    coverage.SYSTEM = system
    baseline = coverage.baseline_file(workload, name)
    with coverage.new_middleware(workload) as mw:
        coverage.register_indexes(mw, workload, {coverage.index_key(workload, name)})
        return baseline.read_text(), mw.execute(
            baseline.read_text(), parameters=coverage.query_params(workload, baseline))


class ReusableQueries(unittest.TestCase):
    def test_reusable_rewrites_on_every_manifest_group(self):
        # One stored file serves every parameter group. Missing public
        # carriers and silently empty answers can depend on the selected
        # graph key, so cover all 10 groups for each system/query pair.
        for system, workload, name, parameter in (
                ('neo4j', 'finbench', 'tcr-11', 'id'),
                ('kuzu', 'finbench', 'tcr-11', 'id'),
                ('neo4j', 'tpch', 'q18', 'quantity')):
            coverage.SYSTEM = system
            baseline = coverage.baseline_file(workload, name)
            source = baseline.read_text()
            samples = W.samples(workload, baseline)
            with self.subTest(system=system, workload=workload, query=name):
                self.assertGreaterEqual(samples, 10)
                with coverage.new_middleware(workload) as mw:
                    coverage.register_indexes(
                        mw, workload, {coverage.index_key(workload, name)})
                    for sample in range(samples):
                        result = mw.execute(
                            source, parameters=W.parameters(workload, baseline, source, sample))
                        self.assertTrue(result.rewritten, result.to_dict())
                        self.assertIn('$' + parameter, result.cypher)
                        self.assertNotIn(parameter, result.specialized)
                        self.assertNotIn('__neug_fill_state_n_rows_', result.cypher)
                        if name == 'tcr-11':
                            self.assertIn('tcr11LoanCount > 0', result.cypher)
                        else:
                            self.assertIn('coalesce(o.tpchQtySum, toFloat(0)) > toFloat($quantity)', result.cypher)

    def test_six_queries_read_the_index_without_fixing_runtime_parameters(self):
        for system, workload, name, parameter, index in CASES:
            with self.subTest(system=system, workload=workload, query=name):
                source, result = result_for(system, workload, name)
                self.assertTrue(result.rewritten, result.to_dict())
                self.assertIn(index, result.indexes)
                if parameter:
                    self.assertIn('$' + parameter, source)
                    self.assertIn('$' + parameter, result.cypher)
                    self.assertNotIn(parameter, result.specialized)
                if name in ('tcr-11', 'q18'):
                    self.assertNotIn('__neug_fill_state_n_rows_', result.cypher)
                if name == 'tcr-11':
                    self.assertIn('tcr11LoanCount > 0', result.cypher)
                if name == 'q18':
                    self.assertIn('coalesce(o.tpchQtySum, toFloat(0)) > toFloat($quantity)', result.cypher)
                    self.assertIn('EXISTS { MATCH (o)<-[:L_ORDER]-(:Lineitem) }', result.cypher)
                if name == 'q6':
                    self.assertEqual(result.route, 'two_hop_count_exclusion')

    def test_key_lifting_refuses_a_parameter_used_in_another_expression(self):
        source = 'MATCH (p:Person {id: $id}) WHERE p.age > $id RETURN p'
        output = 'MATCH (p:Person) WHERE p.id = 3 AND p.age > 3 RETURN p'
        self.assertIsNone(restore_node_key(source, output, 'id', 3, {}, [],
                                           lambda label, key: True))

    def test_key_lifting_refuses_a_key_filtered_fill(self):
        source = 'MATCH (p:Person {id: $id}) RETURN p.id'
        output = 'MATCH (p:Person) WHERE p.id = 3 RETURN p.id'
        fills = {'Person(n)': ['FILL Person(n) FROM ('
                               'MATCH (p:Person) WHERE p.id > 0 RETURN p.id, count(*))']}
        self.assertIsNone(restore_node_key(source, output, 'id', 3, fills, ['Person(n)'],
                                           lambda label, key: True))

    def test_two_hop_rule_requires_the_self_exclusion(self):
        coverage.SYSTEM = 'kuzu'
        source = coverage.baseline_file('lsqb', 'q6').read_text()
        script = (coverage.W.DOCS / 'NeuG/queries/index/lsqb/q6/index.cypher').read_text()
        fills = {'Person(n)': [statement for statement in split_script(script)
                               if classify(statement) == 'fill']}
        self.assertIsNotNone(rewrite_two_hop_count(source, fills, lambda label, key: True))
        self.assertIsNone(rewrite_two_hop_count(source.replace('person1 <> person3', 'person1 = person3'),
                                                fills, lambda label, key: True))

    @unittest.skipUnless(kuzu is not None, 'Kuzu Python is optional')
    def test_q6_parallel_edges_and_zero_interest(self):
        source, result = result_for('kuzu', 'lsqb', 'q6')
        with tempfile.TemporaryDirectory() as directory:
            connection = kuzu.Connection(kuzu.Database(str(Path(directory) / 'graph')))
            for ddl in (
                'CREATE NODE TABLE Person(PersonId INT64, lsqb_q6_neighbor_interest_count INT64, '
                'PRIMARY KEY(PersonId))',
                'CREATE NODE TABLE Tag(TagId INT64, PRIMARY KEY(TagId))',
                'CREATE REL TABLE Person_knows_Person(FROM Person TO Person)',
                'CREATE REL TABLE Person_hasInterest_Tag(FROM Person TO Tag)',
            ):
                connection.execute(ddl)
            for person, count in ((1, 0), (2, 5), (3, 0)):
                connection.execute(f'CREATE (:Person {{PersonId:{person}, '
                                   f'lsqb_q6_neighbor_interest_count:{count}}})')
            for tag in (1, 2):
                connection.execute(f'CREATE (:Tag {{TagId:{tag}}})')
            self.assertEqual(connection.execute(source).get_next()[0], 0)
            self.assertEqual(connection.execute(result.cypher).get_next()[0], 0)
            for left, right in ((1, 2), (1, 2), (2, 3)):
                connection.execute(f'MATCH (a:Person {{PersonId:{left}}}), '
                                   f'(b:Person {{PersonId:{right}}}) '
                                   'CREATE (a)-[:Person_knows_Person]->(b)')
            for person, tag in ((1, 1), (1, 2), (3, 1)):
                connection.execute(f'MATCH (a:Person {{PersonId:{person}}}), '
                                   f'(t:Tag {{TagId:{tag}}}) '
                                   'CREATE (a)-[:Person_hasInterest_Tag]->(t)')
            self.assertEqual(connection.execute(source).get_next()[0], 6)
            self.assertEqual(connection.execute(result.cypher).get_next()[0], 6)

    @unittest.skipUnless(kuzu is not None, 'Kuzu Python is optional')
    def test_tcr10_other_ids_and_empty_count(self):
        source, result = result_for('kuzu', 'finbench', 'tcr-10')
        with tempfile.TemporaryDirectory() as directory:
            connection = kuzu.Connection(kuzu.Database(str(Path(directory) / 'graph')))
            for ddl in (
                'CREATE NODE TABLE Person(id INT64, tcr10InvestCompanyCount INT64, PRIMARY KEY(id))',
                'CREATE NODE TABLE Company(id INT64, PRIMARY KEY(id))',
                'CREATE REL TABLE PersonInvestCompany(FROM Person TO Company, timestamp TIMESTAMP)',
                'CREATE REL TABLE FINBENCH_TCR10_INTERSECTION(FROM Person TO Person, sharedCompanyCount INT64)',
            ):
                connection.execute(ddl)
            for person, count in ((1, 2), (2, 1), (3, 0)):
                connection.execute(f'CREATE (:Person {{id:{person}, tcr10InvestCompanyCount:{count}}})')
            for company in (10, 20):
                connection.execute(f'CREATE (:Company {{id:{company}}})')
            for person, company in ((1, 10), (1, 20), (2, 20)):
                connection.execute(f'MATCH (p:Person {{id:{person}}}), (c:Company {{id:{company}}}) '
                                   "CREATE (p)-[:PersonInvestCompany {timestamp: TIMESTAMP('2022-01-01 00:00:00')}]->(c)")
            for left, right, count in ((1, 1, 2), (1, 2, 1), (2, 1, 1), (2, 2, 1)):
                connection.execute(f'MATCH (a:Person {{id:{left}}}), (b:Person {{id:{right}}}) '
                                   f'CREATE (a)-[:FINBENCH_TCR10_INTERSECTION '
                                   f'{{sharedCompanyCount:{count}}}]->(b)')
            window = dict(start_time=datetime.datetime(2021, 7, 23, 6, 10, 16, 747000),
                          end_time=datetime.datetime(2022, 11, 29, 2, 52, 22, 640000))
            for id1, id2 in ((1, 2), (1, 3), (3, 2), (3, 3), (1, 1)):
                with self.subTest(id1=id1, id2=id2):
                    original = connection.execute(source, dict(window, id1=id1, id2=id2))
                    rewritten = connection.execute(result.cypher, dict(id1=id1, id2=id2))
                    expected = original.get_next() if original.has_next() else None
                    actual = rewritten.get_next() if rewritten.has_next() else None
                    self.assertEqual(actual, expected)

    @unittest.skipUnless(kuzu is not None, 'Kuzu Python is optional')
    def test_tcr11_public_count_handles_present_empty_and_missing_keys(self):
        _, result = result_for('kuzu', 'finbench', 'tcr-11')
        with tempfile.TemporaryDirectory() as directory:
            connection = kuzu.Connection(kuzu.Database(str(Path(directory) / 'graph')))
            connection.execute(
                'CREATE NODE TABLE Person(id INT64, tcr11LoanAmount DOUBLE, '
                'tcr11LoanCount INT64, PRIMARY KEY(id))')
            connection.execute(
                'CREATE (:Person {id: 1, tcr11LoanAmount: 12.34, tcr11LoanCount: 2}), '
                '(:Person {id: 2})')
            expected = {
                1: [12.34, 2],
                2: [0.0, 0],
                99: [0.0, 0],
            }
            for person_id, row in expected.items():
                with self.subTest(person_id=person_id):
                    actual = connection.execute(
                        result.cypher, {'id': person_id}).get_next()
                    self.assertEqual(actual, row)


if __name__ == '__main__':
    unittest.main()
