MATCH (n:Orders) SET n.tpchQ12Mode1 = 0.0 RETURN count(*);

MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
  WHERE l.shipmode = '{shipmode1}' AND l.commitdate < l.receiptdate AND l.shipdate < l.commitdate
    AND l.receiptdate >= date('{date}') AND l.receiptdate < date('{dateEnd}')
WITH o, count(*) AS value0
SET o.tpchQ12Mode1 = value0
RETURN count(*);

MATCH (n:Orders) SET n.tpchQ12Mode2 = 0.0 RETURN count(*);

MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
  WHERE l.shipmode = '{shipmode2}' AND l.commitdate < l.receiptdate AND l.shipdate < l.commitdate
    AND l.receiptdate >= date('{date}') AND l.receiptdate < date('{dateEnd}')
WITH o, count(*) AS value0
SET o.tpchQ12Mode2 = value0
RETURN count(*);
