// A1: A on Orders — late lineitems per order (EXISTS of Q4 as count > 0)
ALTER TABLE Orders ADD IF NOT EXISTS tpchLateCnt INT64 DEFAULT 0;
FILL Orders(tpchLateCnt) FROM (
  MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
  WHERE l.commitdate < l.receiptdate
  RETURN o.id, count(*)
);
