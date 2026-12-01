MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
WITH o, sum(l.quantity) AS value0
SET o.tpchQtySum = value0
RETURN count(*);
