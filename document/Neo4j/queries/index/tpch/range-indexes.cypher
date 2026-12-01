// Range indexes on Neo4j+ index properties, so a query can seek the keys whose stored value
// it filters on instead of scanning every node of the label: Q7 (customer nation of an order)
// and Q12 (per-order ship-mode counts > 0). Created once after the static build; the
// per-parameter builds of Q12 update them like any property write.
CREATE RANGE INDEX tpch_orders_custnation IF NOT EXISTS FOR (n:Orders) ON (n.tpchCustNation);
CREATE RANGE INDEX tpch_orders_q12mode1 IF NOT EXISTS FOR (n:Orders) ON (n.tpchQ12Mode1);
CREATE RANGE INDEX tpch_orders_q12mode2 IF NOT EXISTS FOR (n:Orders) ON (n.tpchQ12Mode2);
CALL db.awaitIndexes(3600);
