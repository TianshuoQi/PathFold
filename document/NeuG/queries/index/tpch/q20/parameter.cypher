// A6 for the sample's [date, dateEnd) year; drop the previous A6 index before rebuilding.
FILL PartSupp(tpchShipQty) FROM (
  MATCH (l:Lineitem)-[:L_PS]->(ps:PartSupp)
  WHERE l.shipdate >= CAST('{}' AS DATE) AND l.shipdate < CAST('{}' AS DATE)
  RETURN ps.id, sum(l.quantity)
);
