// First build: run index.cypher first. Rebuild: use render_bi_node_indexes.apply_setup.
// Fixed parameter values are persisted as literals in the FILL source.
FILL PERSON(bi8MessageCount) FROM (
  MATCH(p:PERSON)<-[:HASCREATOR]-(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
  WHERE t.name=$tag AND m.creationDate > $startDate AND m.creationDate < $endDate 
  RETURN p.id,count(m)
);
