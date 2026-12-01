MATCH (p:Part) SET p.tpchQ19Rev1 = 0.0, p.tpchQ19Rev2 = 0.0, p.tpchQ19Rev3 = 0.0 RETURN count(*);

MATCH (l:Lineitem)-[:L_PART]->(p:Part)
WHERE (l.shipmode = 'AIR' OR l.shipmode = 'AIR REG') AND l.shipinstruct = 'DELIVER IN PERSON'
WITH p,
     sum(CASE WHEN l.quantity >= toFloat({quantity1}) AND l.quantity <= toFloat({quantity1}) + 10.0 THEN l.extendedprice * (1.0 - l.discount) ELSE 0.0 END) AS revenue1,
     sum(CASE WHEN l.quantity >= toFloat({quantity2}) AND l.quantity <= toFloat({quantity2}) + 10.0 THEN l.extendedprice * (1.0 - l.discount) ELSE 0.0 END) AS revenue2,
     sum(CASE WHEN l.quantity >= toFloat({quantity3}) AND l.quantity <= toFloat({quantity3}) + 10.0 THEN l.extendedprice * (1.0 - l.discount) ELSE 0.0 END) AS revenue3
SET p.tpchQ19Rev1 = revenue1, p.tpchQ19Rev2 = revenue2, p.tpchQ19Rev3 = revenue3
RETURN count(*);
