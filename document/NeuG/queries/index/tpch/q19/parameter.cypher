// A13 for the sample's quantity1/quantity2/quantity3; drop the previous A13 indexes before
// rebuilding. Brand, container and size stay in the query as filters on the key.
FILL Part(tpchQ19Rev1) FROM (
  MATCH (l:Lineitem)-[:L_PART]->(p:Part)
  WHERE (l.shipmode = 'AIR' OR l.shipmode = 'AIR REG') AND l.shipinstruct = 'DELIVER IN PERSON'
    AND l.quantity >= CAST({} AS DOUBLE) AND l.quantity <= CAST({} AS DOUBLE) + 10.0
  RETURN p.id, sum(l.extendedprice * (1.0 - l.discount))
);
FILL Part(tpchQ19Rev2) FROM (
  MATCH (l:Lineitem)-[:L_PART]->(p:Part)
  WHERE (l.shipmode = 'AIR' OR l.shipmode = 'AIR REG') AND l.shipinstruct = 'DELIVER IN PERSON'
    AND l.quantity >= CAST({} AS DOUBLE) AND l.quantity <= CAST({} AS DOUBLE) + 10.0
  RETURN p.id, sum(l.extendedprice * (1.0 - l.discount))
);
FILL Part(tpchQ19Rev3) FROM (
  MATCH (l:Lineitem)-[:L_PART]->(p:Part)
  WHERE (l.shipmode = 'AIR' OR l.shipmode = 'AIR REG') AND l.shipinstruct = 'DELIVER IN PERSON'
    AND l.quantity >= CAST({} AS DOUBLE) AND l.quantity <= CAST({} AS DOUBLE) + 10.0
  RETURN p.id, sum(l.extendedprice * (1.0 - l.discount))
);
