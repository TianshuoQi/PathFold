// First build: execute this file, then parameter.cypher with literal parameters.
// Parameter rebuild: use render_bi_node_indexes.apply_setup to unregister old FILL definitions.
ALTER TABLE PERSON ADD IF NOT EXISTS bi16MessageCountA INT64 DEFAULT 0;
ALTER TABLE PERSON ADD IF NOT EXISTS bi16MessageCountB INT64 DEFAULT 0;
// First build: run index.cypher first. Rebuild: use render_bi_node_indexes.apply_setup.
// Fixed parameter values are persisted as literals in the FILL source.
FILL PERSON(bi16MessageCountA) FROM (
  MATCH(p:PERSON)<-[:HASCREATOR]-(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
  WHERE t.name='Marc_Gicquel' AND m.creationDate >= TIMESTAMP('2012-07-26 00:00:00.000000') AND m.creationDate < TIMESTAMP('2012-07-27 00:00:00.000000') RETURN
  p.id,count(DISTINCT m)
);
FILL PERSON(bi16MessageCountB) FROM (
  MATCH(p:PERSON)<-[:HASCREATOR]-(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
  WHERE t.name='Romania' AND m.creationDate >= TIMESTAMP('2012-05-08 00:00:00.000000') AND m.creationDate < TIMESTAMP('2012-05-09 00:00:00.000000')
  RETURN p.id,count(DISTINCT m)
);
