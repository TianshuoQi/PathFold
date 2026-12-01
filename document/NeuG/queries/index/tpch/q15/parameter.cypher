// A11 for the sample's [date, dateEnd) quarter; drop the previous A11 index before rebuilding.
FILL Supplier(tpchQuarterRev) FROM (
  MATCH (l:Lineitem)-[:L_SUPP]->(s:Supplier)
  WHERE l.shipdate >= CAST('{}' AS DATE) AND l.shipdate < CAST('{}' AS DATE)
  RETURN s.id, sum(l.extendedprice * (1.0 - l.discount))
);
