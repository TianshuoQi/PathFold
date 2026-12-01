"""BI location paths: retain selective endpoints without changing bag semantics."""
import unittest

from checks import selected_plan
import bi_fixture as gaps


class BILocationRewrites(unittest.TestCase):
    def setUp(self):
        self.fixture = gaps.BIIndexFixture(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def execute(self, sql, rewrite=False):
        return self.fixture.execute(sql, rewrite)

    def setup_graph(self, row_first=False, duplicate=False, restricted=False):
        statements = [
            'CREATE NODE TABLE Person(id INT64,country STRING,PRIMARY KEY(id))',
            'CREATE NODE TABLE Place(id INT64,name STRING,PRIMARY KEY(id))',
            'CREATE REL TABLE InPlace(FROM Person TO Place)',
            'CREATE REL TABLE PartOf(FROM Place TO Place)',
            'CREATE REL TABLE Knows(FROM Person TO Person)',
            'CREATE REL TABLE CountryRow(FROM Person TO Place)',
            "CREATE (:Place {id:1,name:'target'}),(:Place {id:2,name:'other'}),"
            "(:Place {id:3,name:'city1'}),(:Place {id:4,name:'city2'})",
            'CREATE ' + ','.join(f'(:Person {{id:{i}}})' for i in range(1, 65)),
            'MATCH(a:Place {id:3}),(b:Place {id:1}) CREATE(a)-[:PartOf]->(b)',
            'MATCH(a:Place {id:4}),(b:Place {id:2}) CREATE(a)-[:PartOf]->(b)',
            'MATCH(p:Person),(c:Place {id:3}) WHERE p.id<=32 CREATE(p)-[:InPlace]->(c)',
            'MATCH(p:Person),(c:Place {id:4}) WHERE p.id>32 CREATE(p)-[:InPlace]->(c)',
        ]
        statements += [f'MATCH(p:Person {{id:{i}}}),(q:Person {{id:{i + 1}}}) '
                       'CREATE(p)-[:Knows]->(q)' for i in range(1, 64)]
        if duplicate:
            statements.append('MATCH(p:Person {id:1}),(c:Place {id:3}) CREATE(p)-[:InPlace]->(c)')
        path = 'MATCH(p:Person)-[:InPlace]->(:Place)-[:PartOf]->(c:Place) '
        node = 'FILL Person(country) FROM (' + path + 'RETURN p.id,c.name)'
        row = 'FILL CountryRow() FROM (' + path
        row += "WHERE c.name='other' " if restricted else ''
        row += 'RETURN p.id,c.id)'
        # Scalar NODE FILL correctly rejects ambiguous carrier witnesses.
        statements += [row] if duplicate else [row, node] if row_first else [node, row]
        for sql in statements:
            self.execute(sql)

    def compare(self, sql, expected):
        self.fixture.compare(sql, expected, hit=True)
        rows, log = self.execute(sql, rewrite=True)
        self.assertEqual(rows, expected)
        return selected_plan(log)

    def selective(self, row_first=False):
        self.setup_graph(row_first=row_first)
        sql = ("MATCH(p:Person)-[:InPlace]->(:Place)-[:PartOf]->(c:Place) "
               "WHERE c.name='target' RETURN p.id ORDER BY p.id")
        plan = self.compare(sql, [[i] for i in range(1, 33)])
        self.assertIn('CountryRow', plan)
        self.assertNotIn('p.country', plan)
        # A retained PK lookup on the carrier must keep its existing priority.
        plan = self.compare(sql.replace("c.name='target'", "c.name='target' AND p.id=1"), [[1]])
        self.assertIn('PK_SCAN(1)', plan)
        self.assertIn('p.country', plan)

    def test_selective_endpoint_node_first(self):
        self.selective()

    def test_selective_endpoint_row_first(self):
        self.selective(row_first=True)

    def test_partial_path_keeps_duplicate_rows_and_outer_relationship(self):
        self.setup_graph(duplicate=True)
        sql = ("MATCH(p:Person)-[:InPlace]->(:Place)-[:PartOf]->(c:Place),"
               "(p)-[:Knows]->(q:Person) WHERE c.name='target' "
               'RETURN p.id,q.id ORDER BY p.id,q.id')
        plan = self.compare(sql, [[1, 2]] + [[i, i + 1] for i in range(1, 33)])
        self.assertIn('CountryRow', plan)
        self.assertIn('Knows', plan)

    def test_partial_path_prefers_filtered_endpoint_over_scalar_carrier(self):
        self.setup_graph()
        sql = ("MATCH(p:Person)-[:InPlace]->(:Place)-[:PartOf]->(c:Place),"
               "(p)-[:Knows]->(q:Person) WHERE c.name='target' "
               'RETURN p.id,q.id ORDER BY p.id,q.id')
        plan = self.compare(sql, [[i, i + 1] for i in range(1, 33)])
        self.assertIn('CountryRow', plan)
        self.assertIn('Knows', plan)

    def test_restricted_materialization_cannot_replace_uncovered_rows(self):
        self.setup_graph(restricted=True)
        sql = ("MATCH(p:Person)-[:InPlace]->(:Place)-[:PartOf]->(c:Place) "
               "WHERE c.name='target' RETURN p.id ORDER BY p.id")
        plan = self.compare(sql, [[i] for i in range(1, 33)])
        self.assertNotIn('CountryRow', plan)
        self.assertIn('p.country', plan)

    def test_more_selective_branch_keeps_scalar_filter(self):
        self.setup_graph()
        for sql in [
            'CREATE NODE TABLE Category(id INT64,name STRING,PRIMARY KEY(id))',
            'CREATE REL TABLE MemberOf(FROM Person TO Category)',
            "CREATE(:Category {id:1,name:'selected'})",
            'MATCH(p:Person),(c:Category) CREATE(p)-[:MemberOf]->(c)',
        ]:
            self.execute(sql)
        sql = ("MATCH(p:Person)-[:InPlace]->(:Place)-[:PartOf]->(c:Place),"
               "(p)-[:MemberOf]->(category:Category) "
               "WHERE c.name='target' AND category.name='selected' RETURN p.id ORDER BY p.id")
        plan = self.compare(sql, [[i] for i in range(1, 33)])
        self.assertIn('p.country', plan)
        self.assertNotIn('CountryRow', plan)


if __name__ == '__main__':
    unittest.main()
