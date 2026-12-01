// First build: execute this file, then parameter.cypher with literal parameters.
// Parameter rebuild: use render_bi_node_indexes.apply_setup to unregister old FILL definitions.
ALTER TABLE TAG ADD IF NOT EXISTS bi2Window1MessageCount INT64 DEFAULT 0;
ALTER TABLE TAG ADD IF NOT EXISTS bi2Window2MessageCount INT64 DEFAULT 0;
// First build: run index.cypher first. Rebuild: use render_bi_node_indexes.apply_setup.
// Fixed parameter values are persisted as literals in the FILL source.
FILL TAG(bi2Window1MessageCount) FROM (
  MATCH(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
  WHERE m.creationDate >= TIMESTAMP('2010-06-09 00:00:00.000000') AND m.creationDate < TIMESTAMP('2010-09-17 00:00:00.000000')
  RETURN t.id,count(m)
);
FILL TAG(bi2Window2MessageCount) FROM (
  MATCH(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
  WHERE m.creationDate >= TIMESTAMP('2010-09-17 00:00:00.000000') AND m.creationDate < TIMESTAMP('2010-12-26 00:00:00.000000')
  RETURN t.id,count(m)
);
