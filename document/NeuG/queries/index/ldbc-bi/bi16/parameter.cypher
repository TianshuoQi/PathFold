// First build: run index.cypher first. Rebuild: use render_bi_node_indexes.apply_setup.
// Fixed parameter values are persisted as literals in the FILL source.
FILL PERSON(bi16MessageCountA) FROM (
  MATCH(p:PERSON)<-[:HASCREATOR]-(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
  WHERE t.name=$tagA AND m.creationDate >= $dateAStart AND m.creationDate < $dateAEnd RETURN
  p.id,count(DISTINCT m)
);
FILL PERSON(bi16MessageCountB) FROM (
  MATCH(p:PERSON)<-[:HASCREATOR]-(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
  WHERE t.name=$tagB AND m.creationDate >= $dateBStart AND m.creationDate < $dateBEnd
  RETURN p.id,count(DISTINCT m)
);
