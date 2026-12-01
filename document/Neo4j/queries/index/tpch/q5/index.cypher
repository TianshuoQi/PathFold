MATCH (o:Orders)
MATCH (o)<-[:L_ORDER]-(l:Lineitem)-[:L_SUPP]->(:Supplier)-[:S_NATION]->(n:Nation)
WITH o, n, sum(l.extendedprice * (1.0 - l.discount)) AS revenue
CREATE (o)-[:TPCH_Q5_LOCAL_REV {revenue: revenue}]->(n)
RETURN count(*);
