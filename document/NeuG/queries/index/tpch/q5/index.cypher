// A8: revenue by order and supplier nation for the Q5 graph-pattern rewrite.
CREATE REL TABLE IF NOT EXISTS TPCH_Q5_LOCAL_REV(
  FROM Orders TO Nation,
  revenue DOUBLE DEFAULT 0.0
);
FILL TPCH_Q5_LOCAL_REV() FROM (
  MATCH (o:Orders)<-[:L_ORDER]-(l:Lineitem)-[:L_SUPP]->(:Supplier)-[:S_NATION]->(n:Nation)
  RETURN o.id, n.id, sum(l.extendedprice * (1.0 - l.discount)) AS revenue
);
