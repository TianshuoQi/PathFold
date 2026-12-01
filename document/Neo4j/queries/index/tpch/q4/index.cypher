MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
  WHERE l.commitdate < l.receiptdate
WITH o, count(*) AS value0
SET o.tpchLateCnt = value0
RETURN count(*);
