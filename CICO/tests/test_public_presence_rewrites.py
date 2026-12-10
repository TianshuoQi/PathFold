"""Pure regressions for generated queries that use published index columns."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cico import queryparts  # noqa: E402
from cico.statements import parse_fill  # noqa: E402


TCR11 = (
    'FILL Person(tcr11LoanAmount, tcr11LoanCount) FROM ('
    'MATCH (source:Person)-[:PersonGuaranteePerson*1..5]->(person:Person) '
    'WITH DISTINCT source, person '
    'MATCH (person)-[:PersonApplyLoan]->(loan:Loan) '
    'WITH DISTINCT source, loan '
    'RETURN source.id, sum(loan.loanAmount), count(loan))'
)
Q18 = (
    'FILL Orders(tpchQtySum) FROM ('
    'MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders) '
    'RETURN o.id, sum(l.quantity))'
)


STATE = {'__neug_fill_state_n_rows_0123456789ab': {'tpchQtySum': None}}
THRESHOLD = (
    'MATCH (o:Orders) WHERE (o.__neug_fill_state_n_rows_0123456789ab > 0) '
    'WITH o, o.{column} AS v WITH o, v WHERE (v > toFloat($t)) '
    'MATCH (c:Customer)<-[:O_CUST]-(o) RETURN c.name, v'
)


class PublicPresenceRewrites(unittest.TestCase):
    def test_public_count_column_is_reused(self):
        fill = parse_fill(TCR11)
        self.assertEqual('tcr11LoanCount', queryparts.fill_public_row_count(fill))

    def test_sum_only_fill_has_no_public_row_count(self):
        fill = parse_fill(Q18)
        self.assertIsNone(queryparts.fill_public_row_count(fill))

    def test_tcr11_guard_uses_the_public_count(self):
        text = ('OPTIONAL MATCH (source:Person {id: $id}) '
                'WHERE source.__neug_fill_state_n_rows_0123456789ab > 0 '
                'RETURN source.tcr11LoanCount')
        changed = queryparts.replace_state_guards_with_public_counts(
            text, {'__neug_fill_state_n_rows_0123456789ab': 'tcr11LoanCount'})
        self.assertIsNotNone(changed)
        rewritten, columns = changed
        self.assertNotIn('__neug_fill_state', rewritten)
        self.assertIn('source.tcr11LoanCount > 0', rewritten)
        self.assertEqual(['source.tcr11LoanCount'], columns)

    def test_q18_threshold_moves_to_the_scan_without_fixing_the_parameter(self):
        text = (
            'MATCH (o:Orders) WHERE (o.__neug_fill_state_n_rows_0123456789ab > 0) '
            'WITH o, CASE WHEN (o.tpchQtySum IS NOT NULL) '
            'THEN o.tpchQtySum ELSE toFloat(0) END AS total_qty '
            'WITH o, total_qty WHERE (total_qty > toFloat($quantity)) '
            'MATCH (c:Customer)<-[:O_CUST]-(o) '
            'RETURN c.name AS c_name, total_qty'
        )
        rewritten = queryparts.push_reusable_aggregate_threshold(
            text, {'Orders(tpchQtySum)': [Q18]}, STATE)
        self.assertIsNotNone(rewritten)
        self.assertNotIn('__neug_fill_state', rewritten)
        self.assertIn('$quantity', rewritten)
        self.assertIn('coalesce(o.tpchQtySum, toFloat(0)) > toFloat($quantity)', rewritten)
        self.assertLess(rewritten.index('coalesce(o.tpchQtySum, toFloat(0)) > toFloat($quantity)'),
                        rewritten.index('MATCH (c:Customer)'))
        self.assertIn('EXISTS { MATCH (o)<-[:L_ORDER]-(:Lineitem) }', rewritten)

    def push(self, fills, column='tpchQtySum', state=None):
        return queryparts.push_reusable_aggregate_threshold(
            THRESHOLD.replace('{column}', column), fills, STATE if state is None else state)

    def test_witness_comes_from_the_defining_fill_only(self):
        other = 'FILL Orders(custCount) FROM (MATCH (o:Orders)-[:O_CUST]->(c:Customer) RETURN o.id, count(*))'
        filtered = ('FILL Orders(tpchQtySum) FROM (MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders) '
                    "WHERE l.returnflag = 'R' RETURN o.id, sum(l.quantity))")
        self.assertIsNone(self.push({'a': [filtered], 'b': [other]}))
        two_hops = ('FILL Orders(tpchQtySum) FROM (MATCH (p:Part)<-[:L_PART]-(l:Lineitem)'
                    '-[:L_ORDER]->(o:Orders) RETURN o.id, sum(l.quantity))')
        self.assertIsNone(self.push({'a': [two_hops], 'b': [other]}))
        rewritten = self.push({'a': [Q18], 'b': [other]})
        self.assertIn('EXISTS { MATCH (o)<-[:L_ORDER]-(:Lineitem) }', rewritten)
        self.assertNotIn('O_CUST]->(:Customer) }', rewritten)

    def test_guard_of_another_fill_is_kept(self):
        self.assertIsNone(self.push({'a': [Q18]}, state={
            '__neug_fill_state_n_rows_0123456789ab': {'otherColumn': None}}))

    def test_witness_follows_the_edge_direction(self):
        reverse = ('FILL Orders(tpchQtySum) FROM (MATCH (o:Orders)<-[:L_ORDER]-(l:Lineitem) '
                   'RETURN o.id, sum(l.quantity))')
        self.assertIn('EXISTS { MATCH (o)<-[:L_ORDER]-(:Lineitem) }', self.push({'a': [reverse]}))
        outgoing = 'FILL Orders(tpchQtySum) FROM (MATCH (o:Orders)-[:O_CUST]->(c:Customer) RETURN o.id, count(c))'
        self.assertIn('EXISTS { MATCH (o)-[:O_CUST]->(:Customer) }', self.push({'a': [outgoing]}))


if __name__ == '__main__':
    unittest.main()
