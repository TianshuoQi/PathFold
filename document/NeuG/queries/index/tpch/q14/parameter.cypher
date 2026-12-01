// A10 for the sample's [date, dateEnd) month; drop the previous A10 index before rebuilding.
FILL Part(tpchMonthRev) FROM (
  MATCH (l:Lineitem)-[:L_PART]->(p:Part)
  WHERE l.shipdate >= CAST('{}' AS DATE) AND l.shipdate < CAST('{}' AS DATE)
  RETURN p.id, sum(l.extendedprice * (1.0 - l.discount))
);
