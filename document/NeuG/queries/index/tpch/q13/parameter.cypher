// A3 for the sample's commentCore ('word1.*word2'); drop the previous A3 index before rebuilding.
FILL Customer(tpchOrderCntFiltered) FROM (
  MATCH (o:Orders)-[:O_CUST]->(c:Customer)
  WHERE NOT o.comment CONTAINS '{}'
  RETURN c.id, count(*)
);
