// A5: A on Orders
ALTER TABLE Orders ADD IF NOT EXISTS tpchQtySum DOUBLE DEFAULT 0.0;
FILL Orders(tpchQtySum) FROM (
  MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
  RETURN o.id, sum(l.quantity)
);
