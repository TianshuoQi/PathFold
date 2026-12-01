MATCH (person1:PERSON { id: 24189255817018 })-[path : KNOWS* ALL SHORTEST 1..]-(person2:PERSON {id: 10995116288363 })
WITH nodes(path) as nodes_in_path, rels(path) as rels_in_path
UNWIND rels_in_path as rel
WITH nodes_in_path, START_NODE(rel) as rel0, END_NODE(rel) as rel1
// START_NODE/END_NODE give the stored direction of each path relationship.
MATCH (rel0:PERSON)-[anchor:KNOWS]->(rel1:PERSON)
OPTIONAL MATCH (rel0:PERSON)<-[:HASCREATOR]-(n:COMMENT:POST)-[:REPLYOF]-(m:COMMENT:POST)-[:HASCREATOR]->(rel1:PERSON)
WITH nodes_in_path, rel0, rel1,
     SUM(CASE n IS NOT NULL WHEN TRUE THEN CASE (label(m) = 'POST' OR label(n) = 'POST') WHEN TRUE THEN 1.0 ELSE 0.5 END ELSE 0.0 END) AS edgeWeight
WITH nodes_in_path, SUM(edgeWeight) AS pathWeight
UNWIND nodes_in_path as node
WITH nodes_in_path, COLLECT(node.id) as personIdsInPath, pathWeight
RETURN personIdsInPath, pathWeight
ORDER BY pathWeight DESC