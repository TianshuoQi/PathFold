// First build: run index.cypher first. Rebuild: use render_bi_node_indexes.apply_setup.
// Fixed parameter values are persisted as literals in the FILL source.
FILL TAG(bi2Window1MessageCount) FROM (
  MATCH(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
  WHERE m.creationDate >= $windowStart AND m.creationDate < $windowMid
  RETURN t.id,count(m)
);
FILL TAG(bi2Window2MessageCount) FROM (
  MATCH(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
  WHERE m.creationDate >= $windowMid AND m.creationDate < $windowEnd
  RETURN t.id,count(m)
);
