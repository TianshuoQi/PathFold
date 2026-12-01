// Historical TPC-H manual scalar manifest. The default setup replaces Q5 A8
// with the Orders-to-Nation relation from NeuG/queries/index/tpch/q5/index.cypher.
// A3, A6 and A9-A13 are filled per parameter by q{3,12,13,14,15,19,20}/parameter.cypher.
// See NeuG/docs/benchmark/workloads/tpch.md for the shared Exp1 Part1 protocol.

// IS2: P on Supplier
ALTER TABLE Supplier ADD IF NOT EXISTS tpchNationR STRING DEFAULT '';
ALTER TABLE Supplier ADD IF NOT EXISTS tpchRegion STRING DEFAULT '';
FILL Supplier(tpchNationR, tpchRegion) FROM (
  MATCH (s:Supplier)-[:S_NATION]->(n:Nation)-[:N_REGION]->(r:Region)
  RETURN s.id, n.name, r.name
);

// A9: A on Orders, per parameter — filled by q3/parameter.cypher
ALTER TABLE Orders ADD IF NOT EXISTS tpchRevShippedAfter DOUBLE DEFAULT 0.0;

// A1: A on Orders — late lineitems per order (EXISTS of Q4 as count > 0)
ALTER TABLE Orders ADD IF NOT EXISTS tpchLateCnt INT64 DEFAULT 0;
FILL Orders(tpchLateCnt) FROM (
  MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
  WHERE l.commitdate < l.receiptdate
  RETURN o.id, count(*)
);

// A8: A on Orders — revenue from suppliers in the customer's own nation (cyclic source pattern)
ALTER TABLE Orders ADD IF NOT EXISTS tpchLocalRev DOUBLE DEFAULT 0.0;
FILL Orders(tpchLocalRev) FROM (
  MATCH (o:Orders)<-[:L_ORDER]-(l:Lineitem)-[:L_SUPP]->(:Supplier)-[:S_NATION]->(:Nation)<-[:C_NATION]-(:Customer)<-[:O_CUST]-(o)
  RETURN o.id, sum(l.extendedprice * (1.0 - l.discount))
);

// IO2: P on Orders
ALTER TABLE Orders ADD IF NOT EXISTS tpchCustNation STRING DEFAULT '';
FILL Orders(tpchCustNation) FROM (
  MATCH (o:Orders)-[:O_CUST]->(:Customer)-[:C_NATION]->(n:Nation)
  RETURN o.id, n.name
);

// IO3: P on Orders
ALTER TABLE Orders ADD IF NOT EXISTS tpchCustRegion STRING DEFAULT '';
FILL Orders(tpchCustRegion) FROM (
  MATCH (o:Orders)-[:O_CUST]->(:Customer)-[:C_NATION]->(:Nation)-[:N_REGION]->(r:Region)
  RETURN o.id, r.name
);

// A2: A on Orders (1.0 keeps the SUM source free of an implicit INT64->DOUBLE cast)
ALTER TABLE Orders ADD IF NOT EXISTS tpchRetRevenue DOUBLE DEFAULT 0.0;
ALTER TABLE Orders ADD IF NOT EXISTS tpchRetCnt INT64 DEFAULT 0;
FILL Orders(tpchRetRevenue, tpchRetCnt) FROM (
  MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
  WHERE l.returnflag = 'R'
  RETURN o.id, sum(l.extendedprice * (1.0 - l.discount)), count(*)
);

// A7: A on Nation — stock value of all partsupps of the nation's suppliers
ALTER TABLE Nation ADD IF NOT EXISTS tpchStockValue DOUBLE DEFAULT 0.0;
FILL Nation(tpchStockValue) FROM (
  MATCH (ps:PartSupp)-[:PS_SUPP]->(:Supplier)-[:S_NATION]->(n:Nation)
  RETURN n.id, sum(ps.supplycost * ps.availqty)
);

// A12: A on Orders, per parameter — filled by q12/parameter.cypher (one column per ship mode)
ALTER TABLE Orders ADD IF NOT EXISTS tpchQ12Mode1 INT64 DEFAULT 0;
ALTER TABLE Orders ADD IF NOT EXISTS tpchQ12Mode2 INT64 DEFAULT 0;

// A3: A on Customer, per parameter — filled by q13/parameter.cypher
ALTER TABLE Customer ADD IF NOT EXISTS tpchOrderCntFiltered INT64 DEFAULT 0;

// A10: A on Part, per parameter — filled by q14/parameter.cypher
ALTER TABLE Part ADD IF NOT EXISTS tpchMonthRev DOUBLE DEFAULT 0.0;

// A11: A on Supplier, per parameter — filled by q15/parameter.cypher
ALTER TABLE Supplier ADD IF NOT EXISTS tpchQuarterRev DOUBLE DEFAULT 0.0;

// A5: A on Orders
ALTER TABLE Orders ADD IF NOT EXISTS tpchQtySum DOUBLE DEFAULT 0.0;
FILL Orders(tpchQtySum) FROM (
  MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
  RETURN o.id, sum(l.quantity)
);

// A13: A on Part, per parameter — filled by q19/parameter.cypher (one column per OR branch)
ALTER TABLE Part ADD IF NOT EXISTS tpchQ19Rev1 DOUBLE DEFAULT 0.0;
ALTER TABLE Part ADD IF NOT EXISTS tpchQ19Rev2 DOUBLE DEFAULT 0.0;
ALTER TABLE Part ADD IF NOT EXISTS tpchQ19Rev3 DOUBLE DEFAULT 0.0;

// A6: A on PartSupp, per parameter — filled by q20/parameter.cypher
ALTER TABLE PartSupp ADD IF NOT EXISTS tpchShipQty DOUBLE DEFAULT 0.0;
