// First build: execute this file, then parameter.cypher with literal parameters.
// Parameter rebuild: use render_bi_node_indexes.apply_setup to unregister old FILL definitions.
ALTER TABLE PERSON ADD IF NOT EXISTS bi8MessageCount INT64 DEFAULT 0;
// First build: run index.cypher first. Rebuild: use render_bi_node_indexes.apply_setup.
// Fixed parameter values are persisted as literals in the FILL source.
FILL PERSON(bi8MessageCount) FROM (
  MATCH(p:PERSON)<-[:HASCREATOR]-(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
  WHERE t.name='Elizabeth_I_of_England' AND m.creationDate > TIMESTAMP('2010-06-09 00:00:00.000000') AND m.creationDate < TIMESTAMP('2010-06-19 00:00:00.000000') 
  RETURN p.id,count(m)
);
