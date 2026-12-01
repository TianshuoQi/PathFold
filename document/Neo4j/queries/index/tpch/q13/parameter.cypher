MATCH (n:Customer) SET n.tpchOrderCntFiltered = 0.0 RETURN count(*);

MATCH (o:Orders)-[:O_CUST]->(c:Customer)
  WHERE NOT (o.comment =~ '.*{commentCore}.*')
WITH c, count(*) AS value0
SET c.tpchOrderCntFiltered = value0
RETURN count(*);
