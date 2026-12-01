"""Online BI15 weights checked against independent bag/walk arithmetic."""
import json
from pathlib import Path
import unittest

from bi_fixture import BIIndexFixture
from bi15_online_oracle import InteractionGraph

INPUTS = Path(__file__).resolve().parent / 'inputs'
AGGREGATE = "SUM(CASE WHEN label(m1) = 'POST' OR label(m2) = 'POST' THEN 1.0 ELSE 0.5 END)"
PATTERN = ('MATCH ($s)<-[:HASCREATOR]-(m1:COMMENT:POST)-[:REPLYOF]-(m2:COMMENT:POST)-[:HASCREATOR]->($t) '
           'MATCH (m1)-[:REPLYOF*0..]->(:POST)<-[:CONTAINEROF]-(f:FORUM) '
           'WHERE f.creationDate >= $arg0 AND f.creationDate <= $arg1')


def literal(day):
    return "TIMESTAMP('" + day + "')"


class BI15OnlineWeights(unittest.TestCase):
    def setUp(self):
        self.f = BIIndexFixture(methodName='runTest')
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.g = InteractionGraph()
        for query in [
            'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE FORUM(id INT64,creationDate TIMESTAMP,PRIMARY KEY(id))',
            'CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)',
            'CREATE REL TABLE HASCREATOR(FROM POST TO PERSON,FROM COMMENT TO PERSON)',
            'CREATE REL TABLE REPLYOF(FROM COMMENT TO POST,FROM COMMENT TO COMMENT)',
            'CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST)',
            'CREATE ' + ','.join(f'(:PERSON {{id:{i}}})' for i in range(1, 6)),
        ]:
            self.f.execute(query)
        for node, label in self.g.labels.items():
            self.f.execute(f'CREATE(:{label} {{id:{node}}})')
        for forum, day in self.g.dates.items():
            self.f.execute(f'CREATE(:FORUM {{id:{forum},creationDate:{literal(day)}}})')
        for source, target in self.g.authors:
            self.edge(self.g.labels[source], source, 'HASCREATOR', 'PERSON', target)
        for source, target in self.g.replies:
            self.edge(self.g.labels[source], source, 'REPLYOF', self.g.labels[target], target)
        for source, target in self.g.containers:
            self.edge('FORUM', source, 'CONTAINEROF', 'POST', target)
        for source, target in self.g.carriers:
            self.edge('PERSON', source, 'KNOWS', 'PERSON', target)

    def edge(self, left_label, left, relationship, right_label, right):
        self.f.execute(f'MATCH(a:{left_label} {{id:{left}}}),(b:{right_label} {{id:{right}}}) '
                       f'CREATE(a)-[:{relationship}]->(b)')

    def expression(self, lower, upper, bound=None):
        pattern = PATTERN if bound is None else PATTERN.replace('*0..]', f'*0..{bound}]')
        return f'1.0/(pattern_agg({json.dumps(AGGREGATE)},{json.dumps(pattern)},{literal(lower)},{literal(upper)})+1.0)'

    def edge_query(self, source, target, lower, upper, bound=None, reverse=False):
        edge = f'[p:KNOWS* WSHORTEST({self.expression(lower, upper, bound)}) 1..1]'
        if reverse:
            return f'MATCH(a:PERSON {{id:{target}}})<-{edge}-(b:PERSON {{id:{source}}}) RETURN cost(p)'
        return f'MATCH(a:PERSON {{id:{source}}})-{edge}->(b:PERSON {{id:{target}}}) RETURN cost(p)'

    def install(self, lower, upper):
        for owner, name, kind, fields in self.f.execute('CALL SHOW_INDEXES() RETURN *')[0]:
            if owner.upper() == 'KNOWS' and 'windowInteractionSum' in fields:
                self.f.execute(f"CALL DROP_INDEX('{owner}','{name}') RETURN *")
        text = (INPUTS / 'bi15-online-index.cypher').read_text()
        text = text.replace('$startDate', literal(lower)).replace('$endDate', literal(upper))
        for statement in text.split(';'):
            if statement.strip():
                self.f.execute(statement)

    def assert_cost(self, query, expected, rewrite):
        rows, evidence = self.f.execute(query, rewrite=rewrite)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0][0], expected, places=10)
        return evidence

    def test_window_boundaries_switches_zero_hop_and_parallel_witnesses(self):
        self.assertEqual(self.g.interaction(1, 2, '2020-01-01', '2020-01-31'), 37.5)
        self.assertEqual(self.g.interaction(2, 1, '2020-01-01', '2020-01-31'), 13.5)
        for lower, upper in [('2020-01-01', '2020-01-31'), ('2020-01-01', '2020-01-01'),
                             ('2020-01-31', '2020-01-31'), ('2020-01-02', '2020-01-30'),
                             ('2020-01-01', '2020-01-31')]:
            self.install(lower, upper)
            for source, target in self.g.carriers:
                expected = self.g.weight(source, target, lower, upper)
                for reverse in (False, True):
                    query = self.edge_query(source, target, lower, upper, reverse=reverse)
                    self.assert_cost(query, expected, False)
                    log = self.assert_cost(query, expected, True)
                    if source == 1 and target == 2 and lower == '2020-01-01':
                        self.assertIn('Successfully applied online window aggregate index:', log)
            # The reverse physical KNOWS(2,1) starts with POST and needs its
            # zero-hop root; main and root MATCH may reuse a REPLYOF edge.
            self.assertGreater(self.g.interaction(2, 1, '2020-01-01', '2020-01-31'), 0)
        mismatch = self.edge_query(1, 2, '2020-02-01', '2020-02-01')
        log = self.assert_cost(mismatch, self.g.weight(1, 2, '2020-02-01', '2020-02-01'), True)
        self.assertNotIn('Successfully applied online window aggregate index:', log)

    def test_bounded_root_walk_counts_each_path_without_reusing_global_visited(self):
        self.install('2020-01-01', '2020-01-31')
        for bound in (0, 1, 2, 3):
            for source, target in ((1, 2), (2, 1)):
                expected = self.g.weight(source, target, '2020-01-01', '2020-01-31', bound)
                query = self.edge_query(source, target, '2020-01-01', '2020-01-31', bound)
                self.assert_cost(query, expected, False)
                log = self.assert_cost(query, expected, True)
                self.assertNotIn('Successfully applied online window aggregate index:', log)

    def test_finite_root_walk_retains_repeated_vertices_in_a_cycle(self):
        # No unbounded query/index is built on this cyclic fixture.
        self.edge('COMMENT', 22, 'REPLYOF', 'COMMENT', 21)
        self.g.replies.append((22, 21))
        for bound in (1, 2, 3, 4):
            expected = self.g.weight(1, 2, '2020-01-01', '2020-01-31', bound)
            self.assert_cost(self.edge_query(1, 2, '2020-01-01', '2020-01-31', bound), expected, False)

    def test_original_aggregate_without_carrier_grouping_matches_bag_oracle(self):
        lower, upper = '2020-01-01', '2020-01-31'
        for source, target in ((1, 2), (2, 1), (1, 3)):
            query = PATTERN.replace('($s)', f'(a:PERSON {{id:{source}}})')
            query = query.replace('($t)', f'(b:PERSON {{id:{target}}})')
            query = query.replace(' MATCH (m1)', ' WITH a,b,m1,m2 MATCH (m1)')
            query = query.replace('$arg0', literal(lower)).replace('$arg1', literal(upper))
            query += ' RETURN ' + AGGREGATE
            expected = self.g.interaction(source, target, lower, upper)
            self.assertEqual(self.f.execute(query)[0], [[expected]])

    def test_full_online_shortest_path_matches_independent_dijkstra(self):
        lower, upper = '2020-01-01', '2020-01-31'
        self.install(lower, upper)
        for source, target in ((1, 4), (4, 1), (1, 5)):
            text = (INPUTS / 'bi15-online.cypher').read_text()
            for name, value in dict(person1Id=str(source), person2Id=str(target),
                                    startDate=literal(lower), endDate=literal(upper)).items():
                text = text.replace('$' + name, value)
            expected = self.g.shortest(source, target, lower, upper)
            for rewrite in (False, True):
                self.assert_cost(text, expected, rewrite)

    def test_source_grouping_keeps_destinations_separate_and_refreshes_per_query(self):
        lower, upper = '2020-01-01', '2020-01-31'
        # Two targets share one source; target 3 initially has no witnesses.
        query = (f'MATCH(a:PERSON {{id:1}})-[p:KNOWS* '
                 f'WSHORTEST({self.expression(lower, upper)}) 1..1]->(b:PERSON) '
                 'RETURN b.id,cost(p) ORDER BY b.id')
        def check():
            rows, _ = self.f.execute(query, rewrite=False)
            self.assertEqual([row[0] for row in rows], [2, 3])
            for target, cost in rows:
                self.assertAlmostEqual(cost, self.g.weight(1, target, lower, upper), places=10)
        check()
        # Another author witness changes both the zero/nonzero boundary and
        # the aggregate. No query-local cache may survive this data update.
        self.edge('POST', 10, 'HASCREATOR', 'PERSON', 3)
        self.g.authors.append((10, 3))
        check()
        self.edge('POST', 10, 'HASCREATOR', 'PERSON', 3)
        self.g.authors.append((10, 3))
        check()

    def test_parallel_carriers_reject_unsafe_materialization(self):
        self.edge('PERSON', 1, 'KNOWS', 'PERSON', 2)
        self.g.carriers.append((1, 2))
        lower, upper = '2020-01-01', '2020-01-31'
        self.install(lower, upper)
        query = self.edge_query(1, 2, lower, upper)
        expected = self.g.weight(1, 2, lower, upper)
        self.assert_cost(query, expected, False)
        log = self.assert_cost(query, expected, True)
        self.assertNotIn('Successfully applied online window aggregate index:', log)


if __name__ == '__main__':
    unittest.main()
