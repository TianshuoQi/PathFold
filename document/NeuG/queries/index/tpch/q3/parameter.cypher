// A9 for the sample's date; drop the previous A9 index before rebuilding for another date.
FILL Orders(tpchRevShippedAfter) FROM (
  MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
  WHERE l.shipdate > CAST('{}' AS DATE)
  RETURN o.id, sum(l.extendedprice * (1.0 - l.discount))
);
