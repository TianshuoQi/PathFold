MATCH (n:Supplier) SET n.tpchQuarterRev = 0.0 RETURN count(*);

MATCH (l:Lineitem)-[:L_SUPP]->(s:Supplier)
  WHERE l.shipdate >= date('{date}') AND l.shipdate < date('{dateEnd}')
WITH s, sum(l.extendedprice * (1.0 - l.discount)) AS value0
SET s.tpchQuarterRev = value0
RETURN count(*);
