// A2: A on Orders (1.0 keeps the SUM source free of an implicit INT64->DOUBLE cast)
ALTER TABLE Orders ADD IF NOT EXISTS tpchRetRevenue DOUBLE DEFAULT 0.0;
ALTER TABLE Orders ADD IF NOT EXISTS tpchRetCnt INT64 DEFAULT 0;
FILL Orders(tpchRetRevenue, tpchRetCnt) FROM (
  MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
  WHERE l.returnflag = 'R'
  RETURN o.id, sum(l.extendedprice * (1.0 - l.discount)), count(*)
);
