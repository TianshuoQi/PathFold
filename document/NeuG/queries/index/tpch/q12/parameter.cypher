// A12 for the sample's shipmode1/shipmode2 and [date, dateEnd) year; drop the previous A12
// indexes before rebuilding.
FILL Orders(tpchQ12Mode1) FROM (
  MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
  WHERE l.shipmode = '{}' AND l.commitdate < l.receiptdate AND l.shipdate < l.commitdate
    AND l.receiptdate >= CAST('{}' AS DATE) AND l.receiptdate < CAST('{}' AS DATE)
  RETURN o.id, count(*)
);
FILL Orders(tpchQ12Mode2) FROM (
  MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
  WHERE l.shipmode = '{}' AND l.commitdate < l.receiptdate AND l.shipdate < l.commitdate
    AND l.receiptdate >= CAST('{}' AS DATE) AND l.receiptdate < CAST('{}' AS DATE)
  RETURN o.id, count(*)
);
